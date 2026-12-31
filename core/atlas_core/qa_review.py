"""Independent QA adjudication (experimental): Atlas runs the scenario, a fresh read-only QA agent judges.

The agent gets only raw evidence (input trace, the game's [QA] log lines, screenshot names) for a
neutrally labelled build, plus the acceptance criterion. No runner verdict, no fault label.
Its JSON verdict is recorded next to (never merged with) Atlas's deterministic verdict.
"""
from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Callable

from . import qa_player, runtime_drivers
from .fsutil import atomic_write

VERDICT_RE = re.compile(r"\{[^{}]*\"player_behaviour\"[^{}]*\}", re.S)


def packet(run: dict, label: str, *, require_screenshots: bool = False) -> dict:
    """One merged timeline: inputs and game state lines, each with the runner's clock (seconds)."""
    ev = Path(run["evidence_dir"])
    events = [{"t": t["t"], "kind": "input", **{k: v for k, v in t.items()
                                                if k in ("op", "target", "key", "origin", "file")}}
              for t in run.get("trace", [])]
    events += [{"t": s["t"], "kind": "game_state", "line": s["line"]} for s in run.get("state_lines", [])]
    events.sort(key=lambda e: (e["t"], 0 if e["kind"] == "input" else 1))
    pngs = sorted(ev.glob("*.png"))
    checks = [runtime_drivers.verify_screenshot(p) for p in pngs]
    if require_screenshots and not checks:
        integrity = {"ok": False, "checked": 0, "failures": [{"reason": "no screenshots found"}]}
    else:
        integrity = {
            "ok": all(c["ok"] for c in checks) if checks else True,
            "checked": len(checks),
            "failures": [c for c in checks if not c["ok"]],
        }
    return {"build_label": label,
            "note": "t = seconds since launch on the runner clock; a game_state line's t is when the runner first saw it",
            "timeline": events[:400],
            "screenshots": [p.name for p in pngs],
            "screenshot_integrity": integrity}


BRIEF = """# QA adjudication: {label}

You are reviewing ONE standalone build run. Atlas launched the player, sent real OS input and captured
the game's own state log. You cannot run anything; judge only from the evidence file `{packet}` in this
folder (read it). Do not guess about how the game is implemented.

Acceptance criterion:
{criterion}

Rules:
- Walk the `timeline` in order. Pair every relevant input with the game_state lines that follow it
  BEFORE the next input. A click that landed but is not followed by the expected state change FAILS.
- Cite the exact input (op, target, t) and the exact log line (or say "no state change logged").
- player_behaviour is "passed" only if every part of the criterion is evidenced; otherwise "failed".
- visual is always "pending_review" (you only have file names), owner_acceptance is always "not_claimed".

Reply with your reasoning, then on the LAST line exactly one JSON object:
{{"build_label": "{label}", "player_behaviour": "passed|failed", "citations": ["..."], "visual": "pending_review", "owner_acceptance": "not_claimed"}}
"""


VISUAL_BRIEF = """# QA adjudication (with visual inspection): {label}

You are reviewing ONE build run. Read `{packet}` and inspect EVERY actual screenshot image listed under `{images_dir}/` using your image-reading tool (do not guess from filenames).

Acceptance criterion:
{criterion}

Rules:
- Walk the `timeline` / `screenshots` in order.
- Set `player_behaviour` to `"passed"` only if every behavioural requirement is evidenced; otherwise `"failed"`.
- Set `visual` to `"passed"` only if you actually viewed the screenshot pixels and confirmed the UI renders cleanly without overflow/clipping; `"failed"` if you observe a visual defect; `"blocked"` if you cannot read images.
- `owner_acceptance` is always `"not_claimed"`.

Reply with your reasoning, then on the LAST line exactly one JSON object:
{{"build_label": "{label}", "player_behaviour": "passed|failed", "citations": ["..."], "visual": "passed|failed|blocked", "owner_acceptance": "not_claimed"}}
"""


def extract_verdict(text: str) -> dict | None:
    hits = VERDICT_RE.findall(text or "")
    for h in reversed(hits):
        try:
            return json.loads(h)
        except json.JSONDecodeError:
            continue
    return None


def run_review(state_dir: Path, config_dir: Path, *, scenario_id: str, builds: dict[str, str], criterion: str,
               review_root: Path, agent: str, run_fn: Callable[..., dict], caller: str | None = None,
               inspect_images: bool = False, visual_route_verified: bool = False) -> dict:
    """builds: neutral label -> registered build id. review_root: registered read-only project."""
    rid = "r_" + uuid.uuid4().hex[:10]
    out = {"review_id": rid, "scenario": scenario_id, "criterion": criterion, "agent": agent, "results": []}
    for label, build_id in builds.items():
        run = qa_player.run_scenario(state_dir, config_dir, scenario_id, build_id=build_id)
        d = review_root / rid
        d.mkdir(parents=True, exist_ok=True)
        pkt = packet(run, label, require_screenshots=inspect_images)
        pname = f"packet-{label}.json"
        atomic_write(d / pname, json.dumps(pkt, indent=2))
        if inspect_images and (not visual_route_verified or not pkt["screenshot_integrity"]["ok"]):
            reason = ("no verified multimodal vision route available" if not visual_route_verified
                      else "missing or corrupted screenshot evidence")
            out["results"].append({
                "label": label, "build_id": build_id, "build_sha256": (run.get("build") or {}).get("sha256"),
                "qa_run_id": run["run_id"], "qa_evidence_dir": run["evidence_dir"],
                "runner_verdict": run["verdict"],
                "screenshot_integrity": pkt["screenshot_integrity"],
                "agent_verdict": {"build_label": label, "player_behaviour": run["verdict"].get("player_behaviour"),
                                  "visual": "blocked", "reason": reason,
                                  "owner_acceptance": "not_claimed"},
                "agent_verdict_parsed": True,
            })
            continue
        if inspect_images:
            img_dir = d / f"screenshots-{label}"
            img_dir.mkdir(parents=True, exist_ok=True)
            for name in pkt["screenshots"]:
                src = Path(run["evidence_dir"]) / name
                if src.is_file():
                    shutil.copy2(src, img_dir / name)
            brief = VISUAL_BRIEF.format(label=label, packet=f"{rid}/{pname}",
                                        images_dir=f"{rid}/screenshots-{label}", criterion=criterion)
        else:
            brief = BRIEF.format(label=label, packet=f"{rid}/{pname}", criterion=criterion)
        job = run_fn(agent, brief, cwd=str(review_root), caller=caller, readonly=True, wait=True)
        text = ""
        res = job.get("result")
        if isinstance(res, dict):
            text = res.get("compact") or ""
        verdict = extract_verdict(text)
        if inspect_images and (job.get("status") != "succeeded" or verdict is None):
            verdict = {"build_label": label, "player_behaviour": run["verdict"].get("player_behaviour"),
                       "visual": "blocked", "reason": f"visual review job status={job.get('status')}",
                       "owner_acceptance": "not_claimed"}
        obs_model = job.get("observed_model") or job.get("model_observed")
        out["results"].append({
            "label": label, "build_id": build_id, "build_sha256": (run.get("build") or {}).get("sha256"),
            "qa_run_id": run["run_id"], "qa_evidence_dir": run["evidence_dir"],
            "runner_verdict": run["verdict"],
            "screenshot_integrity": pkt["screenshot_integrity"],
            "agent_job_id": job.get("job_id"), "agent_job_status": job.get("status"),
            "agent_provider": job.get("provider"),
            "observed_model": obs_model,
            "agent_model_observed": obs_model,
            "model_verification": job.get("model_verification"),
            "agent_verdict": verdict, "agent_verdict_parsed": verdict is not None,
            "agent_text_tail": text[-1500:],
        })
    (state_dir / "qa").mkdir(parents=True, exist_ok=True)
    atomic_write(state_dir / "qa" / f"{rid}.json", json.dumps(out, indent=2))
    return out
