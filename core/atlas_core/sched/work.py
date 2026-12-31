"""One step that Atlas itself executes (command, verify, verified agent loop, QA), in its own process.

The host starts it, records its process id, and only then says "go": if the host dies before that, nothing has
run. Once it runs it no longer needs the host. Its result is a file, so a new host can pick it up.
SIGTERM is turned into an exception so that every sandbox started here is stopped before this process ends.
"""
from __future__ import annotations

import json
import signal
import sys
from pathlib import Path

from .. import api, coordination
from ..fsutil import write_json
from . import commands

VERIFY_OUTCOME = {"passed": "succeeded", "blocked": "failed"}


def _verify(spec: dict, out: Path) -> dict:
    lock = coordination.lock_project(Path(spec["root"]), label=f"verify {spec['profile']}", owner=str(api.P().root))
    if lock is None:
        return {"outcome": "failed", "category": "project_busy", "error": "another run is writing in this project"}
    try:
        v = api.verify(spec["profile"], cwd=spec["root"], build_held=spec.get("build_held", False))
    finally:
        coordination.unlock_project(lock)
    return _verdict(v["status"], v.get("code"), v.get("reason"), {"profile": spec["profile"], "steps": _steps(v), "evidence": v.get("evidence_dir")})


def _steps(v: dict) -> list[dict]:
    return [{"id": s.get("id"), "status": s.get("status")} for s in v.get("steps") or []]


def _verdict(status: str, code: str | None, reason: str | None, evidence: dict) -> dict:
    if status == "passed":
        return {"outcome": "succeeded", "verification": evidence}
    category = code or ("check_blocked" if status == "blocked" else "check_failed")
    return {"outcome": "failed", "category": category, "error": reason or f"the check '{evidence.get('profile')}' did not pass ({status})", "verification": evidence}


def _agent_verified(spec: dict, out: Path) -> dict:
    r = api.run_verified(spec["agent"], spec["task"], cwd=spec["cwd"], profile_id=spec["profile"], max_repairs=spec.get("max_repairs", 0),
                         caller="scheduler", provider=spec["route"]["provider"], model=spec["route"]["model"], timeout=spec.get("job_timeout"),
                         client_ref=spec["attempt"], build_held=spec.get("build_held", False))
    last = r["attempts"][-1] if r["attempts"] else {}
    v = last.get("verify") or {}
    res = _verdict("passed" if r["stop_reason"] == "passed" else v.get("status", "failed") if r["stop_reason"] == "blocked" else "failed",
                   v.get("code"), f"stopped: {r['stop_reason']}", {"profile": spec["profile"], "steps": _steps(v), "loop": r["loop_id"], "repairs": max(0, len(r["attempts"]) - 1)})
    if r["stop_reason"] in ("worker_failed", "test_integrity_violation"):
        res["category"] = r["stop_reason"]
    return {**res, "observed_model": last.get("observed_model"), "models": sorted({a["observed_model"] for a in r["attempts"] if a.get("observed_model")})}


def _command(spec: dict, out: Path) -> dict:
    entry = spec["command"]
    if entry.get("builtin"):
        from . import builtin_commands
        return builtin_commands.run(api.P(), entry["builtin"], out)
    return commands.run(api.P(), entry, spec.get("params"), root=Path(spec["root"]), cwd=Path(spec["cwd"]), output=out, timeout=spec["timeout"])


def _qa(spec: dict, out: Path) -> dict:
    r = api.qa(spec["scenario"])
    verdict = r.get("verdict") or {}
    ok = verdict.get("technical") == "passed" and verdict.get("player_behaviour") == "passed"
    return {"outcome": "succeeded" if ok else "failed", "category": None if ok else "check_failed", "error": None if ok else "the QA scenario did not pass",
            "verification": {"scenario": spec["scenario"], **{k: v for k, v in verdict.items() if isinstance(v, str)}}}


KINDS = {"verify": _verify, "agent_verified": _agent_verified, "command": _command, "qa": _qa}


def perform(spec: dict, out: Path) -> dict:
    try:
        return KINDS[spec["kind"]](spec, out)
    except (api.AtlasError, commands.CommandError) as e:
        return {"outcome": "failed", "category": getattr(e, "code", None) or "invalid", "error": str(e)[:500]}


def main(folder: str) -> int:
    d = Path(folder)

    def stop(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)        # once: cleaning up must not be interrupted
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    if sys.stdin.readline().strip() != "go":
        return 3                                             # the host died before it recorded this process
    spec = json.loads((d / "spec.json").read_text(encoding="utf-8"))
    write_json(d / "started.json", {"started": True})
    try:
        result = perform(spec, d / "out")
    except KeyboardInterrupt:
        # The owner's cancel goes through the host, which does not read this file: this is a restart, a logout or a kill.
        result = {"outcome": "interrupted", "category": "interrupted", "error": "the step was stopped from outside, for example by a restart"}
    except Exception as e:                                   # a defect here is a failed step, never a silent one
        result = {"outcome": "failed", "category": "scheduler_error", "error": f"{e.__class__.__name__}: {str(e)[:300]}"}
    write_json(d / "result.json", result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
