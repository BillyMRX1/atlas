"""Opt-in author -> verify -> repair loop .

The worker never gets a shell or Unity. Atlas (the parent) runs registered, argv-only
verification steps from ``config/verify_profiles.yaml`` against the project the worker just
edited, parses the outcome into capped diagnostics, and starts a repair job with those
diagnostics appended to the original brief. Each attempt and its evidence is recorded under
``state/loops/<loop_id>.json``.

Verdicts are deliberately narrow: a passed profile proves only what its steps ran (e.g.
"compile + EditMode passed"); it never claims standalone behaviour or owner acceptance.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
import difflib
import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable


from . import vsandbox
from .fsutil import parse_yaml
from .redact import redact

MAX_COMPILE_ERRORS = 20
MAX_FAILED_TESTS = 10
MAX_MESSAGE_CHARS = 300
MAX_OUTPUT_TAIL = 2000
DEFAULT_MAX_REPAIRS = 2
HARD_MAX_REPAIRS = 3

_CS_ERROR = re.compile(r"^(?P<file>[^\s(]+\.cs)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>CS\d+): (?P<msg>.+)$")


class VerifyError(ValueError):
    def __init__(self, message: str, code: str = "verify_error"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- profiles

def load_profiles(config_dir: Path, shipped: Path | None = None) -> dict:
    """The home's profiles, on top of the shipped ones when `shipped` is given."""
    if shipped is not None:
        return {**load_profiles(shipped), **load_profiles(config_dir)}
    path = config_dir / "verify_profiles.yaml"
    if not path.exists():
        return {}
    try:
        data = parse_yaml(path.read_text(), path) or {}
    except ValueError as e:
        raise VerifyError(str(e), "config") from e
    if not isinstance(data, dict) or not isinstance(data.get("profiles") or {}, dict):
        raise VerifyError(f"{path}: expected `schema_version` and `profiles`", "config")
    if data.get("schema_version") != 1:
        raise VerifyError(f"{path}: unsupported schema_version", "config")
    profiles = data.get("profiles") or {}
    for pid, prof in profiles.items():
        steps = prof.get("steps")
        if not isinstance(steps, list) or not steps:
            raise VerifyError(f"profile {pid}: steps must be a non-empty list", "config")
        for st in steps:
            argv = st.get("argv")
            if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                raise VerifyError(f"profile {pid} step {st.get('id')}: argv must be a list of strings", "config")
            if st.get("parser") not in ("unity_tests", "exit_code", "flutter_analyze", "flutter_test", "junit_xml"):
                raise VerifyError(f"profile {pid} step {st.get('id')}: unknown parser {st.get('parser')}", "config")
    return profiles


def get_profile(config_dir: Path, profile_id: str, project_id: str | None, shipped: Path | None = None) -> dict:
    profiles = load_profiles(config_dir, shipped)
    prof = profiles.get(profile_id)
    if prof is None:
        raise VerifyError(f"unknown verify profile '{profile_id}' (registered: {sorted(profiles)})", "unknown_profile")
    if prof.get("project") and project_id and prof["project"] != project_id:
        raise VerifyError(f"profile '{profile_id}' is registered for project '{prof['project']}', "
                          f"not '{project_id}'", "scope")
    return prof


def _subst(token: str, ctx: dict) -> str:
    out = token
    for k, v in ctx.items():
        out = out.replace("{" + k + "}", v)
    if "{" in out and "}" in out:
        raise VerifyError(f"unresolved placeholder in '{token}'", "config")
    return out


# ---------------------------------------------------------------- parsers

def parse_unity_log(text: str) -> list[dict]:
    seen, errors = set(), []
    for line in text.splitlines():
        m = _CS_ERROR.match(line.strip())
        if not m:
            continue
        key = (m["file"], m["line"], m["code"], m["msg"])
        if key in seen:
            continue
        seen.add(key)
        errors.append({"file": m["file"], "line": int(m["line"]), "code": m["code"],
                       "message": m["msg"][:MAX_MESSAGE_CHARS]})
        if len(errors) >= MAX_COMPILE_ERRORS:
            break
    return errors


def parse_nunit_xml(text: str) -> dict:
    root = ET.fromstring(text)
    run = root if root.tag == "test-run" else root.find(".//test-run")
    if run is None:
        raise VerifyError("no <test-run> in results", "parse")
    counts = {k: int(run.get(k, "0")) for k in ("total", "passed", "failed", "skipped", "inconclusive")}
    failures = []
    for case in root.iter("test-case"):
        if case.get("result") != "Failed":
            continue
        msg = case.find("./failure/message")
        failures.append({"test": case.get("fullname") or case.get("name"),
                         "message": ((msg.text or "") if msg is not None else "").strip()[:MAX_MESSAGE_CHARS]})
        if len(failures) >= MAX_FAILED_TESTS:
            break
    return {"counts": counts, "failures": failures}


def parse_flutter_analyze(text: str) -> dict:
    """Parse `flutter analyze` output lines (`severity • message • file:line:col • rule`)."""
    errors, warnings, infos = [], [], []
    rx = re.compile(r"^\s*(error|warning|info)\s+[•\-]\s+(.+?)\s+[•\-]\s+([^\s:]+:\d+:\d+)\s+[•\-]\s+(\S+)\s*$")
    for line in (text or "").splitlines():
        m = rx.match(line)
        if not m:
            continue
        item = {"severity": m.group(1), "message": m.group(2)[:MAX_MESSAGE_CHARS],
                "location": m.group(3), "rule": m.group(4)}
        if m.group(1) == "error":
            errors.append(item)
        elif m.group(1) == "warning":
            warnings.append(item)
        else:
            infos.append(item)
    return {"errors": errors[:MAX_COMPILE_ERRORS], "warnings_count": len(warnings), "infos_count": len(infos)}


def evaluate_flutter_analyze(stdout_text: str, stderr_text: str, rc: int | None, *, fail_on_warnings: bool = False) -> dict:
    combined = (stdout_text or "") + "\n" + (stderr_text or "")
    parsed = parse_flutter_analyze(combined)
    errs = parsed["errors"]
    if errs or (fail_on_warnings and parsed["warnings_count"] > 0) or (rc not in (0, None) and not errs and parsed["warnings_count"] == 0 and parsed["infos_count"] == 0):
        compile_errs = [{"file": e["location"].split(":")[0],
                         "line": int(e["location"].split(":")[1]),
                         "code": e["rule"], "message": e["message"]} for e in errs]
        return {"status": "compile_error" if errs else "failed", "compile_errors": compile_errs, **parsed}
    return {"status": "passed", "compile_errors": [], **parsed}


def evaluate_flutter_test(machine_ndjson: str | None, rc: int | None) -> dict:
    """Parse `flutter test --machine` NDJSON stream. 0 executed tests or missing stream is never a pass."""
    if not machine_ndjson or not machine_ndjson.strip():
        return {"status": "not_run", "reason": "no flutter test --machine output produced"}
    tests: dict[int, dict] = {}
    results: dict[int, dict] = {}
    errors_by_id: dict[int, list[str]] = {}
    prints_by_id: dict[int, list[str]] = {}
    done_success: bool | None = None
    for line in machine_ndjson.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "testStart":
            test_obj = ev.get("test") or {}
            tid = test_obj.get("id")
            if isinstance(tid, int) and not str(test_obj.get("name", "")).startswith("loading "):
                tests[tid] = test_obj
        elif t == "error":
            tid = ev.get("testID")
            if isinstance(tid, int):
                errors_by_id.setdefault(tid, []).append(str(ev.get("error") or "")[:MAX_MESSAGE_CHARS])
        elif t == "print":
            tid = ev.get("testID")
            msg = str(ev.get("message") or "").strip()
            if isinstance(tid, int) and msg:
                prints_by_id.setdefault(tid, []).append(msg[:MAX_MESSAGE_CHARS])
        elif t == "testDone":
            tid = ev.get("testID")
            if isinstance(tid, int) and not ev.get("hidden", False):
                results[tid] = ev
        elif t == "done":
            if "success" in ev:
                done_success = (ev.get("success") is True)
    if not results:
        return {"status": "not_run", "reason": "0 tests executed"}
    passed = sum(1 for r in results.values() if r.get("result") == "success" and not r.get("skipped"))
    skipped = sum(1 for r in results.values() if r.get("skipped"))
    failed_ids = [tid for tid, r in results.items() if r.get("result") in ("failure", "error")]
    failures = []
    for tid in failed_ids[:MAX_FAILED_TESTS]:
        name = (tests.get(tid) or {}).get("name") or f"test#{tid}"
        err_parts = list(errors_by_id.get(tid) or [])
        for pmsg in prints_by_id.get(tid) or []:
            if any(k in pmsg for k in ("overflowed", "EXCEPTION CAUGHT", "Failed assertion", "Expected:", "Actual:")):
                err_parts.append(pmsg)
        msg = "; ".join(err_parts) or "failed"
        failures.append({"test": name, "message": msg[:MAX_MESSAGE_CHARS]})
    counts = {"total": len(results), "passed": passed, "failed": len(failed_ids), "skipped": skipped, "inconclusive": 0}
    executed_tests = sorted((tests.get(tid) or {}).get("name") or f"test#{tid}"
                            for tid, r in results.items() if not r.get("skipped"))
    if failed_ids or (done_success is False) or (rc not in (0, None)):
        return {"status": "tests_failed", "counts": counts, "failures": failures, "executed_tests": executed_tests}
    if done_success is not True:
        return {"status": "not_run", "reason": "flutter test stream missing terminal done event",
                "counts": counts, "failures": [], "executed_tests": executed_tests}
    if passed == 0:
        return {"status": "not_run", "reason": "0 executed passing tests (all skipped or unrecognized)",
                "counts": counts, "failures": [], "executed_tests": executed_tests}
    return {"status": "passed", "counts": counts, "failures": [], "executed_tests": executed_tests}


def parse_junit_xml(path_or_dir: Path, *, min_mtime: float | None = None,
                    pre_mtimes: dict[Path, int] | None = None,
                    read: Callable[[Path], str | None] | None = None) -> dict:
    """Parse one JUnit XML file or a directory of `TEST-*.xml` files."""
    files = sorted(path_or_dir.glob("*.xml")) if path_or_dir.is_dir() else ([path_or_dir] if path_or_dir.is_file() else [])
    if pre_mtimes is not None:
        files = [f for f in files if f.stat().st_mtime_ns > pre_mtimes.get(f, -1)]
    elif min_mtime is not None:
        files = [f for f in files if f.stat().st_mtime >= min_mtime]
    if not files:
        raise VerifyError(f"no fresh JUnit XML files at {path_or_dir}", "not_run")
    total = failed = skipped = 0
    failures = []
    for f in files:
        text = read(f) if read else f.read_text(errors="replace")
        if text is None:
            raise VerifyError(f"refusing to read {f.name}: not a regular result file inside the project or evidence folder", "not_run")
        root = ET.fromstring(text)
        suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
        for ts in suites:
            try:
                total += int(ts.get("tests", "0"))
                failed += int(ts.get("failures", "0")) + int(ts.get("errors", "0"))
                skipped += int(ts.get("skipped", "0"))
            except ValueError as e:
                raise VerifyError(f"nonnumeric JUnit counter in {f.name}: {e}", "not_run")
            for tc in ts.findall(".//testcase"):
                bad = tc.find("./failure")
                if bad is None:
                    bad = tc.find("./error")
                if bad is not None and len(failures) < MAX_FAILED_TESTS:
                    failures.append({
                        "test": f"{tc.get('classname', '')}.{tc.get('name', '')}".strip("."),
                        "message": (bad.get("message") or bad.text or "failed").strip()[:MAX_MESSAGE_CHARS],
                    })
    passed = max(0, total - failed - skipped)
    return {"counts": {"total": total, "passed": passed, "failed": failed, "skipped": skipped, "inconclusive": 0},
            "failures": failures}


def check_preconditions(preconditions: list[str], project_root: str) -> str | None:
    """Return a block reason if any precondition fails, else None."""
    import shutil as _shutil
    for pre in preconditions or []:
        if pre == "unity_editor_closed" and editor_open_for(project_root):
            return "Unity Editor is open on this project; batch mode cannot run"
        if pre == "flutter_available" and not _shutil.which("flutter"):
            return "flutter CLI not found in PATH"
        if pre == "android_adb_available":
            adb = _shutil.which("adb") or str(Path.home() / "Library/Android/sdk/platform-tools/adb")
            if not Path(adb).exists():
                return "Android adb not found"
        if pre == "xcode_simctl_available":
            try:
                r = subprocess.run(["/usr/bin/xcrun", "simctl", "help"], capture_output=True, text=True, timeout=10)
                if r.returncode != 0:
                    return "Xcode simctl not available on this host"
            except (OSError, subprocess.TimeoutExpired) as e:
                return f"Xcode simctl not available ({e})"
        if pre.startswith("min_free_ram_gb:"):
            try:
                need_gb = float(pre.split(":", 1)[1])
                out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5).stdout
                ps_m = re.search(r"page size of (\d+) bytes", out)
                free_m = re.search(r"Pages free:\s+(\d+)", out)
                inact_m = re.search(r"Pages inactive:\s+(\d+)", out)
                if ps_m and free_m:
                    ps = int(ps_m.group(1))
                    avail = (int(free_m.group(1)) + (int(inact_m.group(1)) if inact_m else 0)) * ps / (1024**3)
                    if avail < need_gb:
                        return f"insufficient free+inactive RAM ({avail:.1f} GB < {need_gb:.1f} GB)"
            except Exception:
                pass
    return None


def _count_skip_markers(snap: dict[str, str]) -> int:
    rx = re.compile(r"(skip\s*:\s*true|@Ignore\b|\.skip\()", re.I)
    return sum(len(rx.findall(txt)) for txt in snap.values())


def _count_assertions(snap: dict[str, str]) -> int:
    rx = re.compile(r"\b(expect|expectLater|assertEquals|assertTrue|assertFalse|assertNotNull|XCTAssert\w*|Assert\.\w+)\s*\(")
    return sum(len(rx.findall(txt)) for txt in snap.values())


def _count_tautological_assertions(snap: dict[str, str]) -> int:
    rx = re.compile(r"(expect\s*\(\s*true\s*,\s*(?:isTrue|equals\s*\(\s*true\s*\)|true)\s*\)|expect\s*\(\s*1\s*,\s*1\s*\)|assert\s*\(\s*true\s*\)|assertTrue\s*\(\s*true\s*\))")
    return sum(len(rx.findall(txt)) for txt in snap.values())


def _count_swallowed_exceptions(snap: dict[str, str]) -> int:
    rx = re.compile(r"(catch\s*(?:\([^)]*\))?\s*\{\s*\}|onError\s*=\s*\([^)]*\)\s*\{\s*\})")
    return sum(len(rx.findall(txt)) for txt in snap.values())


def _total_tests_executed(verify: dict | None) -> int:
    if not verify:
        return 0
    total = 0
    for st in verify.get("steps", []):
        c = st.get("counts") or {}
        if c:
            total += max(0, int(c.get("total", 0)) - int(c.get("skipped", 0)))
    return total


def _executed_test_names(verify: dict | None) -> set[str]:
    if not verify:
        return set()
    names: set[str] = set()
    for st in verify.get("steps", []):
        for n in st.get("executed_tests") or []:
            names.add(str(n))
    return names


def evaluate_unity_step(log_text: str | None, results_text: str | None) -> dict:
    """Classify one Unity test step. Missing evidence is never a pass."""
    errors = parse_unity_log(log_text or "")
    if errors:
        return {"status": "compile_error", "compile_errors": errors}
    if "Scripts have compiler errors." in (log_text or ""):
        # Unity sometimes aborts before itemising CS errors (e.g. first import / asmdef problems).
        extra = [ln.strip()[:MAX_MESSAGE_CHARS] for ln in (log_text or "").splitlines()
                 if "Assembly has" in ln or "error" in ln.lower() and ".asmdef" in ln][:5]
        return {"status": "compile_error", "compile_errors": [], "reason":
                "Unity reported 'Scripts have compiler errors.' without itemised CS errors",
                "log_hints": extra}
    if not results_text:
        return {"status": "not_run", "reason": "no test results file was produced"}
    try:
        parsed = parse_nunit_xml(results_text)
    except (ET.ParseError, ValueError) as e:
        return {"status": "not_run", "reason": f"unreadable results: {e}"}
    c = parsed["counts"]
    if c["total"] == 0:
        return {"status": "not_run", "reason": "0 tests executed", **parsed}
    if c["failed"] > 0:
        return {"status": "tests_failed", **parsed}
    return {"status": "passed", **parsed}


# ---------------------------------------------------------------- steps

def editor_open_for(project_root: str) -> bool:
    try:
        out = subprocess.run(["/bin/ps", "-axo", "command"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in out.splitlines():
        if "Unity.app/Contents/MacOS/Unity" in line and "-batchmode" not in line and project_root in line:
            return True
    return False


def _sandbox_runner(cap: dict, project_root: str, evidence_dir: Path, inside: dict | None = None) -> Callable[..., Any]:
    def run(argv: list[str], *, timeout: float, cwd: str | None = None, **_: Any) -> Any:
        r = vsandbox.run(argv, cap=cap, project_root=project_root, evidence_dir=evidence_dir, cwd=cwd, timeout=timeout, inside=inside)
        if r.stopped == "timeout":
            raise subprocess.TimeoutExpired(argv[:1], timeout)
        if r.stopped:
            raise OSError(f"stopped by the sandbox {r.stopped} limit")
        return r
    return run


def run_profile(profile: dict, project_root: str, evidence_dir: Path,
                runner: Callable[..., Any] | None = None, *, capabilities: dict | None = None,
                grant: str | None = None, inside: dict | None = None) -> dict:
    """Run a registered profile. Steps execute worker-influenced code, so without an injected
    (test) runner every one goes through vsandbox; what cannot be sandboxed or lacks an owner
    grant is reported as blocked and never executed."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    sandbox_info = None
    if runner is None:
        try:
            cap = vsandbox.effective(capabilities or {}, profile)
            vsandbox.require_grant(profile, cap, project_root, grant)
        except vsandbox.SandboxUnavailable as e:
            return {"status": "blocked", "code": e.code, "reason": str(e), "steps": [], **e.details}
        if cap["workspace"] == "copy":
            block = check_preconditions(profile.get("preconditions") or [], project_root)      # about the real project
            if block:
                return {"status": "blocked", "reason": block, "steps": []}
            try:
                copy = vsandbox.disposable_copy(project_root, inside)
            except vsandbox.SandboxUnavailable as e:
                return {"status": "blocked", "code": e.code, "reason": str(e), "steps": []}
            try:
                out = run_profile(profile, str(copy), evidence_dir, _sandbox_runner(cap, str(copy), evidence_dir))
            finally:
                vsandbox.remove_tree(copy.parent)
            return {**out, "sandbox": {"profile": cap["name"], "network": cap["network"], "granted": cap["needs_grant"],
                                       "workspace": "disposable copy"}}
        runner = _sandbox_runner(cap, project_root, evidence_dir, inside)
        sandbox_info = {"profile": cap["name"], "network": cap["network"], "granted": cap["needs_grant"]}
    roots = [evidence_dir, Path(project_root)]

    def read(p: Path | None) -> str | None:
        return vsandbox.safe_read(p, roots, closed=(inside or {}).get("closed", ())) if p else None
    ctx = {"project": project_root, "evidence": str(evidence_dir),
           "unity": profile.get("unity_bin", "")}
    block_reason = check_preconditions(profile.get("preconditions") or [], project_root)
    if block_reason:
        return {"status": "blocked", "reason": block_reason, "steps": []}
    steps_out = []
    overall = "passed"
    for st in profile["steps"]:
        step_block = check_preconditions(st.get("preconditions") or [], project_root)
        if step_block:
            if st.get("optional"):
                steps_out.append({"id": st.get("id"), "status": "skipped", "reason": step_block})
                continue
            steps_out.append({"id": st.get("id"), "status": "blocked", "reason": step_block})
            overall = "blocked"
            break
        argv = [_subst(t, ctx) for t in st["argv"]]
        step_cwd = _subst(st["cwd"], ctx) if st.get("cwd") else None
        t0 = time.time()
        pre_junit_mtimes: dict[Path, int] | None = None
        if st["parser"] == "junit_xml" and st.get("results"):
            res_p0 = Path(_subst(st["results"], ctx))
            jfiles = sorted(res_p0.glob("*.xml")) if res_p0.is_dir() else ([res_p0] if res_p0.is_file() else [])
            pre_junit_mtimes = {jf: jf.stat().st_mtime_ns for jf in jfiles}
        launch_err: str | None = None
        try:
            kw: dict[str, Any] = {"capture_output": True, "text": True, "timeout": int(st.get("timeout_s", 900))}
            if step_cwd is not None:
                kw["cwd"] = step_cwd
            proc = runner(argv, **kw)
            rc, timed_out = proc.returncode, False
            stdout_txt, stderr_txt = getattr(proc, "stdout", "") or "", getattr(proc, "stderr", "") or ""
        except subprocess.TimeoutExpired:
            rc, timed_out = None, True
            stdout_txt, stderr_txt = "", ""
        except OSError as e:
            rc, timed_out = None, False
            stdout_txt, stderr_txt = "", ""
            launch_err = str(e)
        except vsandbox.SandboxUnavailable as e:
            steps_out.append({"id": st.get("id"), "status": "blocked", "code": e.code, "reason": str(e)})
            overall = "blocked"
            break
        rec: dict[str, Any] = {"id": st.get("id"), "argv0": os.path.basename(argv[0]), "rc": rc,
                               "timed_out": timed_out, "duration_s": round(time.time() - t0, 1)}
        if launch_err:
            rec.update(status="not_run", reason=f"failed to execute command: {launch_err}")
        elif timed_out:
            rec.update(status="not_run", reason="step timed out")
        elif st["parser"] == "exit_code":
            rec["status"] = "passed" if rc == 0 else "failed"
            said = redact("\n".join(t.rstrip() for t in (stdout_txt, stderr_txt) if t.strip()))
            if rc != 0 and said:
                rec["output_tail"] = said[-MAX_OUTPUT_TAIL:]
                try:       # the step's own code can write to this folder: never follow what it left there
                    rec["log"] = str(vsandbox.safe_write(evidence_dir, re.sub(r"[^A-Za-z0-9._-]", "_", f"step-{st.get('id')}")[:100] + ".log", said))
                except OSError as e:
                    rec["log_error"] = f"the output could not be stored: {e.__class__.__name__}"
        elif st["parser"] == "flutter_analyze":
            rec.update(evaluate_flutter_analyze(stdout_txt, stderr_txt, rc,
                                                fail_on_warnings=bool(st.get("fail_on_warnings", False))))
        elif st["parser"] == "flutter_test":
            try:       # the step's own code can write to this folder: never follow what it left there
                vsandbox.safe_write(evidence_dir, f"{st.get('id', 'flutter_test')}.ndjson", stdout_txt)
                rec.update(evaluate_flutter_test(stdout_txt, rc))
            except OSError as e:
                rec.update(status="not_run", reason=f"evidence file could not be written safely: {e.__class__.__name__}")
        elif st["parser"] == "junit_xml":
            res_p = Path(_subst(st["results"], ctx)) if st.get("results") else None
            if not res_p:
                rec.update(status="not_run", reason="no junit_xml results path configured")
            else:
                try:
                    parsed = parse_junit_xml(res_p, pre_mtimes=pre_junit_mtimes, read=read)
                    c = parsed["counts"]
                    if c["total"] == 0:
                        rec.update(status="not_run", reason="0 tests executed", **parsed)
                    elif c["failed"] == 0 and c["passed"] == 0 and c["skipped"] > 0:
                        rec.update(status="not_run", reason="all tests skipped", **parsed)
                    elif c["failed"] > 0 or (rc not in (0, None)):
                        rec.update(status="tests_failed", **parsed)
                    else:
                        rec.update(status="passed", **parsed)
                except (ET.ParseError, ValueError) as e:
                    rec.update(status="not_run", reason=f"unreadable junit results: {e}")
        else:
            log_p = Path(_subst(st["log"], ctx)) if st.get("log") else None
            res_p = Path(_subst(st["results"], ctx)) if st.get("results") else None
            rec["evidence"] = [str(p) for p in (log_p, res_p) if p is not None and p.exists()]
            rec.update(evaluate_unity_step(
                read(log_p), read(res_p)))
        steps_out.append(rec)
        if rec["status"] not in ("passed", "skipped"):
            overall = rec["status"]
            break  # later steps are meaningless after a compile error / failure
    out = {"status": overall, "steps": steps_out}
    if sandbox_info:
        out["sandbox"] = sandbox_info
    return out


# ---------------------------------------------------------------- repair brief

def diagnostics_text(verify: dict) -> str:
    lines = []
    for st in verify.get("steps", []):
        if st.get("status") == "passed":
            c = st.get("counts", {})
            lines.append(f"- step {st['id']}: passed ({c.get('passed', '?')}/{c.get('total', '?')})")
            continue
        lines.append(f"- step {st['id']}: {st.get('status')}" + (f" ({st['reason']})" if st.get("reason") else ""))
        for e in st.get("compile_errors", []):
            lines.append(f"  {e['file']}({e['line']}): {e['code']}: {e['message']}")
        for f in st.get("failures", []):
            lines.append(f"  FAILED {f['test']}: {f['message']}")
    if verify.get("status") == "blocked":
        lines.append(f"- blocked: {verify.get('reason')}")
    return "\n".join(lines)


def repair_brief(original_task: str, attempt: int, verify: dict) -> str:
    return (f"{original_task}\n\n"
            f"## Repair attempt {attempt} (Atlas verification feedback)\n"
            "Your previous edits are already in the workspace. Atlas compiled and tested them on the "
            "host and got the result below. Fix ONLY what these diagnostics show, keep the original "
            "scope, never delete or weaken tests to make them pass, and report what you changed.\n\n"
            f"{diagnostics_text(verify)}\n")


# ---------------------------------------------------------------- diff evidence

MAX_DIFF_CHARS = 20000
MAX_SNAPSHOT_FILES = 2000


def snapshot(root: str, globs: list[str]) -> dict:
    base = Path(root)
    snap = {}
    for g in globs:
        for p in sorted(base.glob(g)):
            if len(snap) >= MAX_SNAPSHOT_FILES:
                break
            text = vsandbox.safe_read(p, [base], 512_000)     # never follows a link out of the project
            if text is not None:
                snap[str(p.relative_to(base))] = text
    return snap


def snapshot_diff(before: dict, after: dict) -> dict:
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    chunks = []
    for k in changed:
        chunks.extend(difflib.unified_diff((before.get(k) or "").splitlines(True),
                                           (after.get(k) or "").splitlines(True),
                                           fromfile="a/" + k, tofile="b/" + k))
    text = "".join(chunks)
    return {"files": changed, "diff": text[:MAX_DIFF_CHARS], "truncated": len(text) > MAX_DIFF_CHARS,
            "sha256": hashlib.sha256(text.encode()).hexdigest()}


# ---------------------------------------------------------------- loop

def run_loop(state_dir: Path, *, agent: str, task: str, cwd: str, project_id: str | None, project_root: str,
             profile_id: str, profile: dict, run_fn: Callable[..., dict], max_repairs: int = DEFAULT_MAX_REPAIRS,
             verify_fn: Callable[..., dict] | None = None, caller: str | None = None) -> dict:
    max_repairs = max(0, min(int(max_repairs), HARD_MAX_REPAIRS))
    verify_fn = verify_fn or run_profile
    loop_id = "l_" + uuid.uuid4().hex[:16]
    loops = state_dir / "loops"
    loops.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {"loop_id": loop_id, "agent": agent, "project": project_id, "profile": profile_id,
                              "cwd": cwd, "caller": caller, "max_repairs": max_repairs, "attempts": [],
                              "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    def save():
        (loops / f"{loop_id}.json").write_text(json.dumps(record, indent=2))

    brief = task
    stop = None
    watch = profile.get("watch") or []
    test_globs = profile.get("test_globs") or []
    initial_test_snap = snapshot(project_root, test_globs) if test_globs else None
    initial_skips = _count_skip_markers(initial_test_snap) if initial_test_snap is not None else 0
    initial_assertions = _count_assertions(initial_test_snap) if initial_test_snap is not None else 0
    initial_tautologies = _count_tautological_assertions(initial_test_snap) if initial_test_snap is not None else 0
    initial_swallows = _count_swallowed_exceptions(initial_test_snap) if initial_test_snap is not None else 0
    if profile.get("baseline_before_edit"):
        record["before_verify"] = verify_fn(profile, project_root, state_dir / "loops" / loop_id / "before")
    prev_tests_total = _total_tests_executed(record.get("before_verify"))
    prev_test_names = _executed_test_names(record.get("before_verify"))
    for attempt in range(max_repairs + 1):
        before = snapshot(project_root, watch) if watch else None
        before_tests = snapshot(project_root, test_globs) if test_globs else None
        job = run_fn(agent, brief, cwd=cwd, caller=caller, readonly=False, wait=True)
        obs_model = job.get("observed_model") or job.get("model_observed")
        a: dict[str, Any] = {"attempt": attempt, "job_id": job.get("job_id"), "job_status": job.get("status"),
                             "provider": job.get("provider"),
                             "observed_model": obs_model,
                             "model_observed": obs_model,
                             "model_verification": job.get("model_verification")}
        a["brief_sha256"] = hashlib.sha256(brief.encode()).hexdigest()
        a["brief"] = brief[:MAX_DIFF_CHARS]
        if before is not None:
            a["worker_diff"] = snapshot_diff(before, snapshot(project_root, watch))
        if before_tests is not None:
            after_tests = snapshot(project_root, test_globs)
            deleted = sorted(k for k in before_tests if k not in after_tests)
            added_skips = _count_skip_markers(after_tests) - initial_skips
            dropped_assertions = initial_assertions - _count_assertions(after_tests)
            added_tautologies = _count_tautological_assertions(after_tests) - initial_tautologies
            added_swallows = _count_swallowed_exceptions(after_tests) - initial_swallows
            if deleted or added_skips > 0 or dropped_assertions > 0 or added_tautologies > 0 or added_swallows > 0:
                a["test_integrity"] = {
                    "ok": False,
                    "deleted_test_files": deleted,
                    "added_skip_markers": max(0, added_skips),
                    "dropped_assertions": max(0, dropped_assertions),
                    "added_tautological_assertions": max(0, added_tautologies),
                    "added_swallowed_exceptions": max(0, added_swallows),
                }
                record["attempts"].append(a)
                stop = "test_integrity_violation"
                save()
                break
        record["attempts"].append(a)
        # a worker that ended normally without a final word may still have done its edits: the checks decide
        if job.get("status") not in ("succeeded", "timeout") and job.get("error_category") != "empty_answer":
            stop = "worker_failed"
            save()
            break
        evidence = state_dir / "loops" / loop_id / f"attempt{attempt}"
        v = verify_fn(profile, project_root, evidence)
        a["verify"] = v
        cur_total = _total_tests_executed(v)
        cur_names = _executed_test_names(v)
        missing_names = sorted(prev_test_names - cur_names) if (prev_test_names and cur_names) else []
        if test_globs and ((prev_tests_total > 0 and cur_total < prev_tests_total) or missing_names):
            a["test_integrity"] = {
                "ok": False,
                "reason": (f"executed test count dropped ({cur_total} < {prev_tests_total})"
                           if cur_total < prev_tests_total else f"executed tests disappeared: {missing_names}"),
            }
            stop = "test_integrity_violation"
            save()
            break
        if cur_total > 0:
            prev_tests_total = max(prev_tests_total, cur_total)
        if cur_names:
            prev_test_names = prev_test_names | cur_names
        save()
        if v["status"] == "passed":
            stop = "passed"
            break
        if v["status"] == "blocked":
            stop = "blocked"
            break
        if attempt == max_repairs:
            stop = "repairs_exhausted"
            break
        brief = repair_brief(task, attempt + 1, v)
    record["stop_reason"] = stop
    record["verdict"] = {
        "operation_completed": stop in ("passed", "repairs_exhausted"),
        "profile_passed": stop == "passed",
        # Narrow claims only: compile/tests. Never standalone, visual or owner acceptance.
        "claims": ([f"profile '{profile_id}' passed: " + ", ".join(
            s["id"] for s in record["attempts"][-1]["verify"]["steps"])] if stop == "passed" else []),
        "not_claimed": ["standalone player behaviour", "visual/motion", "owner acceptance"],
    }
    record["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    save()
    return record
