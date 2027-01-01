"""Standalone-player QA scenarios (experimental).

Host-side only: launches a REGISTERED build (config/qa_scenarios.yaml), drives it with real OS
pointer/keyboard input (cliclick / osascript, allowlisted keys), and judges behaviour from the
game's own "[QA] key=value" log lines. Screenshots and frame strips are evidence for a human;
visual verdicts stay "pending_review" unless a person signs off.

Verdict layers (never merged):
  technical     every step's tool call ran (launch, input dispatch, capture)
  player        every assert/wait on game-reported state passed for this exact build
  visual        always "pending_review" here (frames captured, not judged)
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import yaml

from . import platforms
from .fsutil import atomic_write, parse_yaml

KEY_CODES = {"f9": 101}  # allowlisted function keys (macOS virtual key codes)
ALLOWED_KEYS = {"a", "d", "j", "q", "w", "s", "e", "f", "g", "t"}  # letters a scenario may press
RECTS_RE = re.compile(r"\[QA\] rects (?P<body>.*)$")


class QAError(ValueError):
    def __init__(self, message: str, code: str = "qa_error"):
        super().__init__(message)
        self.code = code


def load_config(config_dir: Path) -> dict:
    p = config_dir / "qa_scenarios.yaml"
    if not p.exists():
        raise QAError("no config/qa_scenarios.yaml", "config")
    try:
        d = parse_yaml(p.read_text(encoding="utf-8"), p) or {}
    except ValueError as e:
        raise QAError(str(e), "config") from e
    if d.get("schema_version") != 1:
        raise QAError("qa_scenarios.yaml: unsupported schema_version", "config")
    return d


def build_identity(executable: Path) -> dict:
    h = hashlib.sha256()
    with open(executable, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"executable": str(executable), "sha256": h.hexdigest(), "mtime": executable.stat().st_mtime}


SCREEN_RE = re.compile(r"\[QA\] screen w=(?P<w>\d+) h=(?P<h>\d+)")


def parse_game_screen(log_text: str) -> tuple[int, int] | None:
    m = None
    for m in SCREEN_RE.finditer(log_text):
        pass
    return (int(m["w"]), int(m["h"])) if m else None


def to_points(x: int, y: int, game: tuple[int, int] | None, display: tuple[float, float] | None) -> tuple[int, int]:
    """Game render pixels -> OS pointer points for a fullscreen player.

    Unity fullscreen keeps the game's aspect: uniform scale, centred, letterbox/pillarbox bars.
    """
    if not game or not display:
        return x, y
    k = min(display[0] / game[0], display[1] / game[1])
    ox = (display[0] - game[0] * k) / 2
    oy = (display[1] - game[1] * k) / 2
    return round(ox + x * k), round(oy + y * k)


def parse_rects(log_text: str) -> dict:
    last = None
    for line in log_text.splitlines():
        m = RECTS_RE.search(line)
        if m:
            last = m["body"]
    rects = {}
    for item in (last or "").split(";"):
        if ":" not in item:
            continue
        name, nums = item.split(":", 1)
        try:
            x, y, w, h = (int(v) for v in nums.split(","))
        except ValueError:
            continue
        rects[name] = (x, y, w, h)
    return rects


class Session:
    """One launched player. All OS effects go through injectable callables for tests."""

    def __init__(self, evidence: Path, log_path: Path, run=subprocess.run, popen=subprocess.Popen,
                 clock=time.monotonic, sleep=time.sleep):
        self.evidence, self.log_path = evidence, log_path
        self.run, self.popen, self.clock, self.sleep = run, popen, clock, sleep
        self.proc = None
        self.trace: list[dict] = []
        self.observed: list[dict] = []
        self.state_lines: list[dict] = []   # every [QA] line with the time the runner first saw it
        self._seen = 0
        self.t0 = clock()

    def _t(self) -> float:
        return round(self.clock() - self.t0, 3)

    def log_text(self) -> str:
        try:
            return self.log_path.read_text(errors="replace", encoding="utf-8")
        except OSError:
            return ""

    def launch(self, executable: str, args: list[str]):
        self.proc = self.popen([executable, *args, "-logFile", str(self.log_path)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.trace.append({"t": self._t(), "op": "launch", "pid": self.proc.pid, "args": args})

    def ingest(self, text: str | None = None):
        text = self.log_text() if text is None else text
        new, self._seen = text[self._seen:], len(text)
        for ln in new.splitlines():
            if "[QA]" in ln and "[QA] rects" not in ln:
                self.state_lines.append({"t": self._t(), "line": ln.strip()[:200]})

    def wait_log(self, pattern: str, timeout: float, since: int = 0) -> str | None:
        rx = re.compile(pattern)
        end = self.clock() + timeout
        while self.clock() < end:
            snap = self.log_text()          # one snapshot: timestamp and search the same text
            self.ingest(snap)
            text = snap[since:]
            m = rx.search(text)
            if m:
                self.observed.append({"t": self._t(), "matched": m.group(0)[:200]})
                return m.group(0)
            if self.proc is not None and self.proc.poll() is not None:
                return None
            self.sleep(0.2)
        return None

    def display_points(self) -> tuple[float, float] | None:
        r = self.run(["osascript", "-e", 'tell application "Finder" to get bounds of window of desktop'],
                     capture_output=True, text=True, timeout=10, encoding="utf-8")
        try:
            vals = [float(v) for v in (r.stdout or "").replace(" ", "").split(",")]
            return (vals[2] - vals[0], vals[3] - vals[1])
        except (ValueError, IndexError, AttributeError):
            return None

    def click_point(self, x: int, y: int, label: str):
        self.run(["cliclick", f"m:{x},{y}", "w:150", f"c:{x},{y}"], capture_output=True, timeout=10)
        self.trace.append({"t": self._t(), "op": "click", "target": label, "x": x, "y": y, "origin": "cliclick (OS pointer)"})

    def key(self, key: str, hold: float):
        if key in KEY_CODES:  # function keys have no character: send a single key-code press
            self.run(["osascript", "-e", f'tell application "System Events" to key code {KEY_CODES[key]}'],
                     capture_output=True, timeout=10)
            self.trace.append({"t": self._t(), "op": "key_press", "key": key, "origin": "osascript System Events"})
            return
        if key not in ALLOWED_KEYS:
            raise QAError(f"key '{key}' not in allowlist {sorted(ALLOWED_KEYS)}", "scope")
        se = 'tell application "System Events" to key {} "{}"'
        self.run(["osascript", "-e", se.format("down", key)], capture_output=True, timeout=10)
        self.trace.append({"t": self._t(), "op": "key_down", "key": key, "origin": "osascript System Events"})
        self.sleep(hold)
        self.run(["osascript", "-e", se.format("up", key)], capture_output=True, timeout=10)
        self.trace.append({"t": self._t(), "op": "key_up", "key": key})

    def screenshot(self, name: str) -> str:
        p = self.evidence / f"{name}.png"
        self.run(["screencapture", "-x", str(p)], capture_output=True, timeout=15)
        self.trace.append({"t": self._t(), "op": "screenshot", "file": p.name})
        return str(p)

    def stop(self):
        self.ingest()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.trace.append({"t": self._t(), "op": "stop"})




def clean_save_dir(d: Path, protected: list[str] | None = None) -> dict:
    """Empty a registered, isolated save folder before launch (clean-save runs). `protected` are names from the
    home's qa_scenarios.yaml (`protected_save_names`), for save folders that QA must never touch."""
    support = (Path.home() / "Library" / "Application Support").resolve()
    d = d.resolve()
    if support not in d.parents or any(n.casefold() in str(d).casefold() for n in protected or []):
        raise QAError(f"refusing to clean save dir outside isolated QA data: {d}", "scope")
    removed = []
    if d.is_dir():
        for p in d.iterdir():
            if p.is_file():
                p.unlink()
                removed.append(p.name)
    return {"dir": str(d), "removed": removed}


def run_mobile_scenario(
    state_dir: Path,
    sc: dict,
    build: dict,
    scenario_id: str,
    bid: str,
    driver_factory: Callable[..., Any] | None = None,
) -> dict:
    """Execute an Android or iOS declarative scenario via RuntimeDriver."""
    from . import runtime_drivers as rd

    platform = sc.get("platform") or build.get("platform")
    run_id = "qa_" + uuid.uuid4().hex[:12]
    evidence = state_dir / "qa" / run_id
    evidence.mkdir(parents=True, exist_ok=True)
    if driver_factory is not None:
        drv = driver_factory(platform, evidence, sc, build)
    elif platform == "android":
        drv = rd.AndroidAdbDriver(
            evidence,
            serial=sc.get("serial") or build.get("serial"),
            avd_name=sc.get("avd") or build.get("avd"),
            target_package=build.get("package_id"),
            min_free_ram_gb=float(sc.get("min_free_ram_gb", 4.0)),
        )
    elif platform == "ios":
        drv = rd.IOSSimctlDriver(evidence)
    else:
        raise QAError(f"unsupported mobile platform '{platform}'", "config")

    rec: dict[str, Any] = {
        "run_id": run_id,
        "scenario": scenario_id,
        "build_id": bid,
        "platform": platform,
        "steps": [],
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    pf = drv.preflight()
    if pf.get("status") != "ready":
        rec["stop_reason"] = "blocked"
        rec["block_reason"] = pf.get("reason")
        rec["verdict"] = {"technical": "blocked", "player_behaviour": "blocked", "visual": "blocked", "owner_acceptance": "not_claimed"}
        rec["evidence_dir"] = str(evidence)
        atomic_write(evidence / "qa_run.json", json.dumps(rec, indent=2))
        return rec

    technical_ok, behaviour_ok, stop_reason = True, True, "completed"
    timeout_s = sc.get("timeout_s")
    deadline = (time.monotonic() + float(timeout_s)) if timeout_s is not None else None
    cancelled_exc: KeyboardInterrupt | None = None
    try:
        prep = drv.prepare_environment(sc.get("environment") or {})
        if deadline is not None and time.monotonic() > deadline:
            stop_reason, technical_ok, behaviour_ok = "timeout", False, False
        elif prep.get("status") != "ready":
            stop_reason, technical_ok, behaviour_ok = "blocked", False, False
            rec["block_reason"] = prep.get("reason")
        else:
            if build.get("apk_path"):
                inst = drv.install_build(build)
                if deadline is not None and time.monotonic() > deadline:
                    stop_reason, technical_ok, behaviour_ok = "timeout", False, False
                elif inst.get("status") != "installed":
                    stop_reason, technical_ok, behaviour_ok = "install_failed", False, False
                    rec["block_reason"] = inst.get("reason")
            if stop_reason == "completed" and build.get("package_id") and not sc.get("skip_auto_launch"):
                launch_res = drv.launch(build)
                if deadline is not None and time.monotonic() > deadline:
                    stop_reason, technical_ok, behaviour_ok = "timeout", False, False
                elif launch_res.get("status") != "launched":
                    stop_reason, technical_ok, behaviour_ok = "launch_failed", False, False
                    rec["block_reason"] = launch_res.get("reason") or "app launch failed"
            if stop_reason == "completed":
                for i, st in enumerate(sc.get("steps") or []):
                    if deadline is not None and time.monotonic() > deadline:
                        stop_reason, technical_ok, behaviour_ok = "timeout", False, False
                        break
                    res = drv.dispatch_action(st)
                    rec["steps"].append({"i": i, "op": res.op, "ok": res.ok, "detail": res.detail, "reason": res.reason})
                    if deadline is not None and time.monotonic() > deadline:
                        stop_reason, technical_ok, behaviour_ok = "timeout", False, False
                        break
                    if not res.ok:
                        behaviour_ok = False
                        if st.get("abort_on_fail"):
                            stop_reason = f"step_{i}_failed"
                            break
    except subprocess.TimeoutExpired as e:
        stop_reason, technical_ok, behaviour_ok = "timeout", False, False
        rec["error"] = f"timeout after {e.timeout}s"
    except KeyboardInterrupt as e:
        stop_reason, technical_ok, behaviour_ok = "cancelled", False, False
        cancelled_exc = e
    except Exception as e:
        stop_reason, technical_ok, behaviour_ok = "error", False, False
        rec["error"] = str(e)
    finally:
        # Collect logs BEFORE teardown; catch BaseException so KeyboardInterrupt never skips teardown
        try:
            drv.collect_logs("runtime.log")
        except KeyboardInterrupt as e:
            if cancelled_exc is None:
                stop_reason, technical_ok, behaviour_ok = "cancelled", False, False
                cancelled_exc = e
        except Exception as log_err:
            rec["log_collection_error"] = str(log_err)
        try:
            rec["teardown"] = drv.teardown()
        except KeyboardInterrupt as e:
            if cancelled_exc is None:
                stop_reason, technical_ok, behaviour_ok = "cancelled", False, False
                cancelled_exc = e
        except Exception as td_err:
            rec["teardown_error"] = str(td_err)

    rec["stop_reason"] = stop_reason
    rec["verdict"] = {
        "technical": "passed" if technical_ok else ("failed" if stop_reason in ("timeout", "cancelled", "error") else "blocked"),
        "player_behaviour": "passed" if behaviour_ok and stop_reason == "completed" else ("blocked" if not technical_ok and stop_reason == "blocked" else "failed"),
        "visual": "pending_review",
        "owner_acceptance": "not_claimed",
    }
    rec["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    atomic_write(evidence / "qa_run.json", json.dumps(rec, indent=2))
    rec["evidence_dir"] = str(evidence)
    if cancelled_exc is not None:
        raise cancelled_exc
    return rec


def run_scenario(state_dir: Path, config_dir: Path, scenario_id: str,
                 session_factory: Callable[..., Session] | None = None, build_id: str | None = None,
                 scenario_file: Path | None = None, driver_factory: Callable[..., Any] | None = None) -> dict:
    if scenario_file is not None:
        cfg = yaml.safe_load(Path(scenario_file).read_text(encoding="utf-8")) or {}
        if cfg.get("schema_version") != 1:
            raise QAError(f"{scenario_file}: unsupported schema_version", "config")
    else:
        cfg = load_config(config_dir)
    sc = (cfg.get("scenarios") or {}).get(scenario_id)
    if sc is None:
        raise QAError(f"unknown scenario '{scenario_id}'", "unknown_scenario")
    bid = build_id or sc.get("build")
    build = (cfg.get("builds") or {}).get(bid)
    if build is None:
        raise QAError(f"scenario '{scenario_id}' names unregistered build '{bid}'", "scope")
    sc = {**sc, "build": bid}
    platform = sc.get("platform") or build.get("platform")
    if platform == "android":  # the app runs in an emulator or phone; Atlas only talks to it through adb
        return run_mobile_scenario(state_dir, sc, build, scenario_id, bid, driver_factory=driver_factory)
    if platform == "ios":      # the app runs in the iOS Simulator, which only macOS has
        if platforms.NAME != "macos":
            raise QAError("an iOS scenario needs macOS with Xcode", "unsupported_system")
        return run_mobile_scenario(state_dir, sc, build, scenario_id, bid, driver_factory=driver_factory)
    if scenario_file is not None:
        reg_builds = (load_config(config_dir).get("builds") or {}) if (config_dir / "qa_scenarios.yaml").is_file() else {}
        if bid not in reg_builds or reg_builds[bid].get("executable") != build.get("executable"):
            raise QAError(f"scenario_file desktop build '{bid}' must be registered in qa_scenarios.yaml", "scope")
    exe = Path(build["executable"]).expanduser()
    if not exe.is_file():
        raise QAError(f"build executable missing: {exe}", "build_missing")
    if session_factory is None:
        # A desktop build contains worker-written code and would run with the owner's full permissions.
        raise QAError("desktop QA is blocked: running this build needs a sandboxed window session, which Atlas does not "
                      "have yet. Missing capability: sandboxed window-server access for project builds", "approval_required")
    run_id = "qa_" + uuid.uuid4().hex[:12]
    evidence = state_dir / "qa" / run_id
    evidence.mkdir(parents=True, exist_ok=True)
    s = session_factory(evidence, evidence / "player.log")
    rec: dict[str, Any] = {"run_id": run_id, "scenario": scenario_id, "build_id": sc["build"],
                           "build": build_identity(exe), "platform": "macOS standalone (Development)",
                           "steps": [], "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    technical_ok, player_ok, stop_reason = True, True, "completed"
    if build.get("clean_save_dir"):
        rec["clean_save"] = clean_save_dir(Path(build["clean_save_dir"]).expanduser(), cfg.get("protected_save_names"))
    try:
        s.launch(str(exe), list(build.get("args") or []))
        for i, st in enumerate(sc["steps"]):
            op = st["op"]
            r: dict[str, Any] = {"i": i, "op": op}
            mark = len(s.log_text())
            if op == "wait":
                hit = s.wait_log(st["log"], float(st.get("timeout_s", 20)), since=st.get("since_start") and 0 or 0)
                r.update(expect=st["log"], ok=hit is not None, observed=hit)
                player_ok &= r["ok"]
            elif op == "focus":
                x, y = st["x"], st["y"]
                s.click_point(x, y, "focus")
                hit = s.wait_log(r"\[QA\] focus=True", float(st.get("timeout_s", 8)), since=0)
                if hit is None:  # first click may only activate the app: one re-click, then blocked
                    s.click_point(x, y, "focus-retry")
                    hit = s.wait_log(r"\[QA\] focus=True", 5, since=0)
                r.update(ok=hit is not None)
                if hit is None:
                    stop_reason, technical_ok = "blocked_focus", False
                    rec["steps"].append(r)
                    break
            elif op == "click":
                rect, end = None, s.clock() + float(st.get("appear_timeout_s", 5))
                while rect is None:  # targets are reported asynchronously (telemetry flush)
                    rect = parse_rects(s.log_text()).get(st["target"])
                    if rect is not None or s.clock() >= end:
                        break
                    s.sleep(0.1)
                if rect is None:
                    r.update(ok=False, reason=f"target '{st['target']}' not on screen (no reported rect)")
                    player_ok = False
                else:
                    x, y, w, h = rect
                    game = parse_game_screen(s.log_text())
                    disp = rec.setdefault("display_points", s.display_points())
                    rec["game_screen_px"] = game
                    px, py = to_points(x + w // 2, y + h // 2, game, disp)
                    s.click_point(px, py, st["target"])
                    r.update(ok=True, rect_px=rect, click_points=(px, py))
                    if st.get("expect"):
                        hit = s.wait_log(st["expect"], float(st.get("timeout_s", 5)), since=mark)
                        r.update(expect=st["expect"], effect_observed=hit is not None, observed=hit)
                        player_ok &= hit is not None
            elif op == "key":
                s.key(st["key"], float(st.get("hold_s", 0.3)))
                r["ok"] = True
                if st.get("expect"):
                    hit = s.wait_log(st["expect"], float(st.get("timeout_s", 5)), since=mark)
                    r.update(expect=st["expect"], effect_observed=hit is not None, observed=hit)
                    player_ok &= hit is not None
            elif op == "key_until":  # hold an allowlisted key until a game state line appears
                key = st["key"]
                if key not in ALLOWED_KEYS:
                    raise QAError(f"key '{key}' not allowlisted", "scope")
                se = 'tell application "System Events" to key {} "{}"'
                s.run(["osascript", "-e", se.format("down", key)], capture_output=True, timeout=10)
                s.trace.append({"t": s._t(), "op": "key_down", "key": key, "origin": "osascript System Events"})
                hit = s.wait_log(st["until"], float(st.get("timeout_s", 6)), since=mark)
                s.run(["osascript", "-e", se.format("up", key)], capture_output=True, timeout=10)
                s.trace.append({"t": s._t(), "op": "key_up", "key": key})
                r.update(ok=hit is not None, expect=st["until"], effect_observed=hit is not None, observed=hit)
                player_ok &= hit is not None
            elif op == "type":  # type a short alphanumeric string (e.g. a save name) via System Events
                text = str(st["text"])
                if not re.fullmatch(r"[A-Za-z0-9]{1,16}", text):
                    raise QAError("type: only 1-16 letters/digits are allowed", "scope")
                s.run(["osascript", "-e", f'tell application "System Events" to keystroke "{text}"'],
                      capture_output=True, timeout=10)
                s.trace.append({"t": s._t(), "op": "type", "text": text, "origin": "osascript System Events"})
                r["ok"] = True
                if st.get("expect"):
                    hit = s.wait_log(st["expect"], float(st.get("timeout_s", 5)), since=mark)
                    r.update(expect=st["expect"], effect_observed=hit is not None, observed=hit)
                    player_ok &= hit is not None
            elif op == "screenshot":
                r.update(ok=True, file=s.screenshot(st["name"]))
            elif op == "frames":
                files = []
                for k in range(int(st.get("count", 4))):
                    files.append(s.screenshot(f"{st['name']}_{k:02d}"))
                    s.sleep(float(st.get("interval_s", 0.1)))
                r.update(ok=True, files=files)
            elif op == "key_frames":  # hold a key while capturing frames (motion evidence)
                key = st["key"]
                if key not in ALLOWED_KEYS:
                    raise QAError(f"key '{key}' not allowlisted", "scope")
                se = 'tell application "System Events" to key {} "{}"'
                s.run(["osascript", "-e", se.format("down", key)], capture_output=True, timeout=10)
                s.trace.append({"t": s._t(), "op": "key_down", "key": key, "origin": "osascript System Events"})
                files = []
                for k in range(int(st.get("count", 4))):
                    s.sleep(float(st.get("interval_s", 0.15)))
                    files.append(s.screenshot(f"{st['name']}_{k:02d}"))
                s.run(["osascript", "-e", se.format("up", key)], capture_output=True, timeout=10)
                s.trace.append({"t": s._t(), "op": "key_up", "key": key})
                r.update(ok=True, files=files)
                if st.get("expect"):
                    hit = s.wait_log(st["expect"], float(st.get("timeout_s", 5)), since=mark)
                    r.update(expect=st["expect"], effect_observed=hit is not None, observed=hit)
                    player_ok &= hit is not None
            else:
                raise QAError(f"unknown op '{op}'", "config")
            rec["steps"].append(r)
    finally:
        s.stop()
    rec["trace"] = s.trace
    rec["state_lines"] = s.state_lines
    rec["observed"] = s.observed
    rec["stop_reason"] = stop_reason
    rec["verdict"] = {
        "technical": "passed" if technical_ok else "blocked",
        "player_behaviour": ("passed" if player_ok and stop_reason == "completed" else
                             "blocked" if stop_reason != "completed" else "failed"),
        "visual": "pending_review",
        "owner_acceptance": "not_claimed",
    }
    rec["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    atomic_write(evidence / "qa_run.json", json.dumps(rec, indent=2))
    rec["evidence_dir"] = str(evidence)
    return rec
