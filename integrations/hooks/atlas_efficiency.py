#!/usr/bin/env python3
"""Atlas efficiency digest and advisory hook (deterministic, local, read-only).

    atlas_efficiency.py digest [--project ID] [--since ISO|--hours N] [--until ISO] [--json]
    atlas_efficiency.py hook --harness claude|codex      (hook JSON on stdin)

Reads only: Atlas events log, Atlas job records, config/projects.yaml, each project's
.ai/state.json, and, for context/quota, the calling harness's own native telemetry
(the Claude Code transcript's latest usage plus its settings' autoCompactWindow; the Codex
rollout's latest token_count record). Never stores prompts, transcripts or task text.
The hook keeps a few counters per session under <atlas>/state/hooks/ for debouncing.
The hook always fails open: on any error it prints nothing and exits 0.
Disable with ATLAS_HOOKS_DISABLE=1 or by creating <atlas>/state/hooks/DISABLED.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path(os.environ.get("ATLAS_TARGET_HOME") or Path.home())
ROOT = Path(os.environ.get("ATLAS_HOME") or HOME / ".atlas")          # the user's home, never the code folder
UTC = timezone.utc

# Advisory thresholds (heuristics, not limits). Context bands are % of the harness's real window.
CONTEXT_BANDS = (50, 70, 85)
CONTEXT_HYSTERESIS = 10          # re-arm a band only after dropping this far below it (e.g. after compaction)
QUOTA_BANDS = (90, 97)           # only where the harness reports quota itself (Codex)
POLLS_PER_RUN_NOTICE = 5         # MCP atlas_job checks for one job before a notice
HANDOFF_BURST = (8, 30)          # >= 8 updates by this caller within 30 min -> notice (no hard cap)
HANDOFF_BURST_COOLDOWN_MIN = 60
STALE_AFTER_MIN = 15             # worker outcome newer than the handoff by this much -> notice once
FRONTIER_ONLY_MIN = 90           # no worker run for a project with a worker policy for this long ...
FRONTIER_ONLY_GROWTH = 0.20      # ... while this session's context grew by >= 20% of its window
FRONTIER_ONLY_COOLDOWN_MIN = 120
HEAVY_CHECK_INTERVAL_S = int(os.environ.get("ATLAS_HOOK_HEAVY_INTERVAL_S", "60"))  # log/job scans <= 1/min/session
TAIL_BYTES = 768 * 1024


# ------------------------------------------------------------------ helpers

def ts(s) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        return None


def now() -> datetime:
    return datetime.now(UTC)


def read_tail(path: Path, nbytes: int = TAIL_BYTES) -> list[str]:
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - nbytes))
        data = fh.read().decode("utf-8", "replace")
    lines = data.splitlines()
    return lines[1:] if size > nbytes else lines          # first line may be partial


def load_projects() -> list[dict]:
    import yaml  # Atlas venv dependency
    cfg = yaml.safe_load((ROOT / "config" / "projects.yaml").read_text()) or {}
    out = []
    for p in cfg.get("projects") or []:
        path = Path(str(p.get("path", "")).replace("~", str(HOME), 1)).expanduser()
        try:
            path = path.resolve()
        except OSError:
            pass
        out.append({"id": p.get("id"), "root": path, "access": p.get("access"),
                    "worker_policy": (p.get("worker_policy") or {}).get("mode", "inherit")})
    return out


def project_for(cwd: str | None, projects: list[dict]) -> dict | None:
    if not cwd:
        return None
    try:
        c = Path(cwd).expanduser().resolve()
    except OSError:
        return None
    best = None
    for p in projects:
        r = p["root"]
        if (c == r or r in c.parents) and (best is None or len(str(r)) > len(str(best["root"]))):
            best = p
    return best


def load_events(since: datetime | None = None) -> list[dict]:
    rows = []
    for f in sorted((ROOT / "logs").glob("events-*.ndjson")):
        with open(f, errors="replace") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                t = ts(e.get("ts"))
                if t and (since is None or t >= since):
                    e["_t"] = t
                    rows.append(e)
    return rows


def load_jobs() -> list[dict]:
    keep = ("job_id", "agent", "caller", "project", "provider", "requested_model", "observed_model",
            "status", "error_category", "duration_s", "write", "created_at", "ended_at")
    out = []
    for f in (ROOT / "state" / "jobs").glob("j_*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        j = {k: d.get(k) for k in keep}
        j["_start"], j["_end"] = ts(j["created_at"]), ts(j["ended_at"])
        out.append(j)
    return sorted(out, key=lambda j: j["_start"] or datetime.min.replace(tzinfo=UTC))


def handoff_state(project: dict) -> dict | None:
    f = project["root"] / ".ai" / "state.json"
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    return {"version": d.get("version"), "updated_at": ts(d.get("updated_at")), "updated_by": d.get("updated_by")}


# ------------------------------------------------------- native harness telemetry

def claude_context(transcript: str | None) -> dict | None:
    """Latest API usage from the Claude Code transcript; window = settings' autoCompactWindow
    for that model (the base Claude Code uses for its own context %). None if unknown."""
    if not transcript or not Path(transcript).is_file():
        return None
    usage = model = None
    for line in reversed(read_tail(Path(transcript))):
        if '"usage"' not in line:
            continue
        try:
            m = (json.loads(line).get("message") or {})
        except ValueError:
            continue
        if isinstance(m, dict) and m.get("usage") and m.get("role", "assistant") == "assistant":
            usage, model = m["usage"], m.get("model")
            break
    if not usage:
        return None
    tokens = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    window = None
    try:
        ms = json.loads((HOME / ".claude" / "settings.json").read_text()).get("modelSettings") or {}
        for key, val in ms.items():
            if model and (model == key or model.startswith(key)) and isinstance(val, dict):
                window = val.get("autoCompactWindow") or window
    except (OSError, ValueError):
        pass
    return {"tokens": tokens, "window": window, "model": model,
            "pct": round(100 * tokens / window, 1) if window else None, "quota": None,
            "source": "claude transcript usage + settings autoCompactWindow"}


def codex_context(transcript: str | None) -> dict | None:
    """Latest token_count record in the Codex rollout: last request tokens, window, rate limits."""
    if not transcript or not Path(transcript).is_file():
        return None
    for line in reversed(read_tail(Path(transcript))):
        if '"token_count"' not in line:
            continue
        try:
            p = json.loads(line).get("payload") or {}
        except ValueError:
            continue
        if p.get("type") != "token_count":
            continue
        info = p.get("info") or {}
        last = info.get("last_token_usage") or {}
        window = info.get("model_context_window")
        tokens = int(last.get("input_tokens") or 0)            # includes cached input
        quota = None
        rl = p.get("rate_limits") or {}
        if rl.get("primary") or rl.get("secondary"):
            quota = {name: {"used_percent": (rl.get(name) or {}).get("used_percent"),
                            "window_minutes": (rl.get(name) or {}).get("window_minutes"),
                            "resets_at": (rl.get(name) or {}).get("resets_at")}
                     for name in ("primary", "secondary") if rl.get(name)}
        return {"tokens": tokens, "window": window, "model": None,
                "pct": round(100 * tokens / window, 1) if (window and tokens) else None,
                "quota": quota, "source": "codex rollout token_count"}
    return None


# ------------------------------------------------------------------ digest

def _fmt_min(td: timedelta | None) -> str:
    return "n/a" if td is None else f"{td.total_seconds() / 60:.0f} min"


def digest(project_id: str | None, since: datetime, until: datetime) -> dict:
    projects = load_projects()
    if project_id:
        projects = [p for p in projects if p["id"] == project_id]
    ev = [e for e in load_events(since) if e["_t"] <= until]
    jobs = [j for j in load_jobs() if j["_start"] and since <= j["_start"] <= until]
    report = {"window": {"since": since.isoformat(), "until": until.isoformat()},
              "telemetry_notes": [
                  "Worker runs, loads, MCP atlas_job checks and handoff updates come from Atlas records.",
                  "CLI `atlas jobs` checks, builds, tests and other work outside Atlas are not logged: absence is not zero activity.",
                  "agent.load caller/project exist only for events after the attribution change; earlier loads are unattributed.",
                  "Context and quota come only from harness-native telemetry (see `hook`); none is stored here."],
              "projects": []}
    polls_by_caller: dict = {}
    mcp_users = set()
    for e in ev:
        if e.get("kind") == "mcp.tool":
            mcp_users.add(e.get("caller"))
            if e.get("tool") == "atlas_job":
                polls_by_caller[e.get("caller")] = polls_by_caller.get(e.get("caller"), 0) + 1
    for p in projects:
        pj = [j for j in jobs if j["project"] == p["id"]]
        runs = {}
        for j in pj:
            k = f"{j['agent'] or '(no agent)'} | caller={j['caller'] or 'unrecorded'} | {j['status']}"
            runs[k] = runs.get(k, 0) + 1
        durs = [j["duration_s"] for j in pj if isinstance(j["duration_s"], (int, float))]
        loads, loads_unattr = {}, 0
        for e in ev:
            if e.get("kind") == "agent.load" and e.get("status") == "loaded":
                if "project" not in e:
                    loads_unattr += 1
                elif e.get("project") == p["id"]:
                    k = f"{e.get('agent')} | caller={e.get('caller') or 'unrecorded'}"
                    loads[k] = loads.get(k, 0) + 1
        hand = sorted([e for e in ev if e.get("kind") == "handoff.update" and e.get("project") == p["id"]],
                      key=lambda e: e["_t"])
        gaps = [(b["_t"] - a["_t"]).total_seconds() / 60 for a, b in zip(hand, hand[1:])]
        span_h = ((hand[-1]["_t"] - hand[0]["_t"]).total_seconds() / 3600) if len(hand) > 1 else None
        hs = handoff_state(p)
        last_outcome = max((j["_end"] for j in pj if j["_end"]), default=None)
        last_hand = hand[-1]["_t"] if hand else None
        fresh = None
        if last_hand and last_outcome:
            fresh = (f"last handoff {_fmt_min(last_hand - last_outcome)} after last worker outcome"
                     if last_hand >= last_outcome else
                     f"stale: last handoff {_fmt_min(last_outcome - last_hand)} before last worker outcome")
        tail = (f"; window ended {_fmt_min(until - last_hand)} after last handoff") if last_hand else ""
        last_run = max((j["_start"] for j in pj), default=None)
        callers = sorted({j["caller"] for j in pj if j["caller"]})
        report["projects"].append({
            "project": p["id"], "worker_policy": p["worker_policy"],
            "worker_runs": len(pj), "runs_by_agent_caller_status": runs,
            "unattributed_caller_runs": sum(1 for j in pj if not j["caller"]),
            "worker_duration_s": {"total": round(sum(durs), 1), "median": round(statistics.median(durs), 1),
                                  "max": round(max(durs), 1)} if durs else None,
            "loads_by_agent_caller": loads, "loads_unattributed_in_window": loads_unattr,
            "mcp_job_checks_per_run_by_caller": {
                c: None if c not in mcp_users else {"checks": polls_by_caller.get(c, 0),
                    "runs": sum(1 for j in jobs if j["caller"] == c),
                    "per_run": round(polls_by_caller.get(c, 0) / max(1, sum(1 for j in jobs if j["caller"] == c)), 1)}
                for c in callers},
            "handoff_updates": len(hand),
            "handoff_updates_per_active_hour": round(len(hand) / span_h, 1) if span_h else None,
            "handoff_gap_min": {"median": round(statistics.median(gaps), 1), "min": round(min(gaps), 1)} if gaps else None,
            "handoff_current_state_file": {"version": hs["version"], "updated_at": hs["updated_at"].isoformat() if hs and hs["updated_at"] else None,
                            "by": hs["updated_by"]} if hs else None,
            "handoff_vs_last_worker_outcome": (fresh or "n/a (no worker outcome or no handoff in window)") + tail,
            "minutes_since_last_worker_run": round((until - last_run).total_seconds() / 60) if last_run else None,
        })
    return report


def print_digest(r: dict) -> None:
    print(f"Atlas efficiency digest  {r['window']['since']}  ->  {r['window']['until']}")
    for p in r["projects"]:
        print(f"\n[{p['project']}]  worker_policy={p['worker_policy']}")
        print(f"  worker runs: {p['worker_runs']}  (caller unrecorded: {p['unattributed_caller_runs']})")
        for k, v in sorted(p["runs_by_agent_caller_status"].items()):
            print(f"    {v:3d}  {k}")
        print(f"  worker duration: {p['worker_duration_s'] or 'n/a'}")
        print(f"  specialist loads (attributed): {p['loads_by_agent_caller'] or 'none recorded'}"
              f"   unattributed loads in window (all projects): {p['loads_unattributed_in_window']}")
        mc = {c: (v if v is not None else "n/a: no MCP use recorded (CLI checks are not logged)")
              for c, v in p["mcp_job_checks_per_run_by_caller"].items()}
        print(f"  MCP atlas_job checks per run: {mc or 'n/a'}")
        print(f"  handoff updates: {p['handoff_updates']}  per active hour: {p['handoff_updates_per_active_hour']}"
              f"  gaps(min): {p['handoff_gap_min']}")
        print(f"  handoff freshness (window): {p['handoff_vs_last_worker_outcome']}")
        print(f"  handoff state file now: {p['handoff_current_state_file']}")
        print(f"  minutes since last worker run: {p['minutes_since_last_worker_run']}")
    print("\nNotes:")
    for n in r["telemetry_notes"]:
        print(f"  - {n}")


# ------------------------------------------------------------------ hook

def _state_path(harness: str, session: str) -> Path:
    d = ROOT / "state" / "hooks"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{harness}-{session}")[:120]
    return d / f"{safe}.json"


def _prune(d: Path, days: int = 7) -> None:
    cutoff = time.time() - days * 86400
    for f in d.glob("*.json"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def evaluate(harness: str, payload: dict, st: dict, t: datetime) -> list[str]:
    """Return advisory notices (possibly none) and update debounce state in place."""
    notes: list[str] = []
    projects = load_projects()
    proj = project_for(payload.get("cwd"), projects)
    in_atlas = proj is not None or project_for(payload.get("cwd"), [{"id": "atlas", "root": ROOT.resolve()}]) is not None
    if not in_atlas:
        return notes
    ctx = (claude_context if harness == "claude" else codex_context)(payload.get("transcript_path"))

    # 1. context bands with hysteresis
    if ctx and ctx.get("pct") is not None:
        pct = ctx["pct"]
        st.setdefault("first_tokens", ctx["tokens"])
        last = st.get("ctx_band", 0)
        band = max([b for b in CONTEXT_BANDS if pct >= b], default=0)
        if last and pct < last - CONTEXT_HYSTERESIS:
            st["ctx_band"] = last = band                       # dropped (compaction / new context): re-arm
        if band > last:
            st["ctx_band"] = band
            msg = {50: "consider an Atlas handoff checkpoint at the next milestone",
                   70: "after the current bounded task, checkpoint and prefer a fresh session resumed via atlas_project_context",
                   85: "checkpoint the Atlas handoff now, before compaction or interruption"}[band]
            notes.append(f"context ~{pct:.0f}% of {ctx['window']:,}-token window: {msg}.")
    # 2. quota (only when the harness itself reports it)
    if ctx and ctx.get("quota"):
        for name, q in ctx["quota"].items():
            used = q.get("used_percent")
            if used is None:
                continue
            band = max([b for b in QUOTA_BANDS if used >= b], default=0)
            key = f"quota_{name}_{q.get('resets_at')}"
            if band > st.get(key, 0):
                st[key] = band
                win = q.get("window_minutes")
                label = "weekly" if win and win >= 7 * 1440 else (f"{win // 60}h" if win else name)
                notes.append(f"{label} quota {used:.0f}% used: keep the handoff current; avoid optional exploration.")

    if not proj:
        return notes
    if t.timestamp() - st.get("heavy_at", 0) < HEAVY_CHECK_INTERVAL_S:
        return notes
    st["heavy_at"] = t.timestamp()
    caller = harness
    ev = load_events(t - timedelta(hours=3))
    jobs = [j for j in load_jobs() if j["_start"] and j["_start"] >= t - timedelta(days=2)]
    pjobs = [j for j in jobs if j["project"] == proj["id"]]

    # 3. polling on the caller's latest job
    mine = [j for j in jobs if j["caller"] == caller]
    if mine:
        j = mine[-1]
        end = (j["_end"] or t) + timedelta(seconds=90)
        checks = sum(1 for e in ev if e.get("kind") == "mcp.tool" and e.get("tool") == "atlas_job"
                     and e.get("caller") == caller and j["_start"] <= e["_t"] <= end)
        if checks >= POLLS_PER_RUN_NOTICE and st.get("poll_job") != j["job_id"]:
            st["poll_job"] = j["job_id"]
            notes.append(f"{checks} atlas_job checks for one worker run: for long runs use the blocking CLI with a "
                         "long shell timeout or the harness's completion notification, else check every few minutes.")
    # 4. handoff burst (advisory, no cap)
    n_recent = sum(1 for e in ev if e.get("kind") == "handoff.update" and e.get("project") == proj["id"]
                   and e.get("by") == caller and e["_t"] >= t - timedelta(minutes=HANDOFF_BURST[1]))
    if n_recent >= HANDOFF_BURST[0] and t.timestamp() - st.get("burst_at", 0) > HANDOFF_BURST_COOLDOWN_MIN * 60:
        st["burst_at"] = t.timestamp()
        notes.append(f"{n_recent} handoff updates in {HANDOFF_BURST[1]} min: checkpoint meaningful state changes, "
                     "not routine steps (each update is a full-context call).")
    # 5. stale handoff after a worker outcome
    hs = handoff_state(proj)
    done = [j for j in pjobs if j["_end"]]
    if hs and hs["updated_at"] and done:
        j = max(done, key=lambda j: j["_end"])
        if j["_end"] - hs["updated_at"] > timedelta(minutes=STALE_AFTER_MIN) and st.get("stale_job") != j["job_id"] \
                and t - j["_end"] > timedelta(minutes=STALE_AFTER_MIN):
            st["stale_job"] = j["job_id"]
            notes.append(f"handoff v{hs['version']} predates worker result {j['job_id']} by "
                         f"{_fmt_min(j['_end'] - hs['updated_at'])}: checkpoint if it changed the next action.")
    # 6. long frontier-only stretch where a worker policy exists (advisory only)
    if proj["worker_policy"] not in (None, "inherit", "direct_only") and ctx and ctx.get("window"):
        last_run = max((j["_start"] for j in pjobs), default=None)
        first_seen = st.setdefault("first_seen", t.timestamp())
        long_session = t.timestamp() - first_seen >= FRONTIER_ONLY_MIN * 60
        quiet = long_session and (last_run is None or t - last_run > timedelta(minutes=FRONTIER_ONLY_MIN))
        base = st.get("fo_base_tokens", st.get("first_tokens", ctx["tokens"]))
        if last_run and st.get("fo_last_run") != last_run.isoformat():
            st["fo_last_run"], st["fo_base_tokens"], base = last_run.isoformat(), ctx["tokens"], ctx["tokens"]
        grew = (ctx["tokens"] - base) / ctx["window"] >= FRONTIER_ONLY_GROWTH
        if quiet and grew and t.timestamp() - st.get("fo_at", 0) > FRONTIER_ONLY_COOLDOWN_MIN * 60:
            st["fo_at"], st["fo_base_tokens"] = t.timestamp(), ctx["tokens"]
            notes.append(f"no Atlas worker run for this project in {FRONTIER_ONLY_MIN}+ min while context grew: if "
                         "bounded implementation/tests/mechanical work is queued, a local worker may suit it; "
                         "ignore if the work is strategic.")
    return notes


def run_hook(harness: str) -> int:
    try:
        if os.environ.get("ATLAS_HOOKS_DISABLE") == "1" or (ROOT / "state" / "hooks" / "DISABLED").exists():
            return 0
        payload = json.loads(sys.stdin.read() or "{}")
        event = payload.get("hook_event_name") or ""
        session = str(payload.get("session_id") or "unknown")
        path = _state_path(harness, session)
        try:
            st = json.loads(path.read_text())
        except (OSError, ValueError):
            st = {}
            _prune(path.parent)
        t = now()
        if event == "PreCompact":
            # Claude Code: stdout becomes compaction-summary instructions (no extra model call).
            if harness == "claude" and project_for(payload.get("cwd"), load_projects()):
                print("Preserve in the summary: the active Atlas project, the current handoff version, "
                      "unfinished delegated jobs, acceptance criteria still unmet, and the exact next action. "
                      "After compaction, write an Atlas handoff checkpoint if state changed since the last one.")
            st["ctx_band"] = 0
            path.write_text(json.dumps(st))
            return 0
        notes = evaluate(harness, payload, st, t)
        path.write_text(json.dumps(st))
        os.chmod(path, 0o600)
        if notes and event in ("PostToolUse", "UserPromptSubmit"):
            msg = "[Atlas advisory] " + " | ".join(notes)
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": msg[:900]}}))
    except Exception:          # fail open, silently
        return 0
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("digest")
    d.add_argument("--project")
    d.add_argument("--since")
    d.add_argument("--until")
    d.add_argument("--hours", type=float, default=24.0)
    d.add_argument("--json", action="store_true")
    h = sub.add_parser("hook")
    h.add_argument("--harness", choices=["claude", "codex"], required=True)
    a = ap.parse_args(argv)
    if a.cmd == "hook":
        return run_hook(a.harness)
    until = ts(a.until) or now()
    since = ts(a.since) or (until - timedelta(hours=a.hours))
    r = digest(a.project, since, until)
    if a.json:
        print(json.dumps(r, indent=2, default=str))
    else:
        print_digest(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
