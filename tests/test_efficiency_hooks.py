"""Advisory hook + digest: debouncing, thresholds, scoping, fail-open. Disposable fixtures only."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "integrations" / "hooks" / "atlas_efficiency.py"
UTC = timezone.utc


def iso(d):
    return d.isoformat()


@pytest.fixture
def fx(tmp_path):
    root, home, proj = tmp_path / "atlas", tmp_path / "home", tmp_path / "proj"
    for d in (root / "config", root / "logs", root / "state" / "jobs", home / ".claude", proj / ".ai"):
        d.mkdir(parents=True)
    (root / "config" / "projects.yaml").write_text(
        f"schema_version: 1\nprojects:\n  - id: demo\n    path: \"{proj}\"\n    access: write\n"
        "    worker_policy: {mode: fixed_worker, provider: pi-local, model: example-local, on_unavailable: ask_leader}\n")
    (home / ".claude" / "settings.json").write_text(json.dumps(
        {"modelSettings": {"claude-test": {"autoCompactWindow": 1000}}, "hooks": {"SessionStart": []}}))
    now = datetime.now(UTC)
    (proj / ".ai" / "state.json").write_text(json.dumps({"version": 3, "updated_at": iso(now - timedelta(hours=2)),
                                                         "updated_by": "codex"}))
    env = {**os.environ, "ATLAS_HOME": str(root), "ATLAS_TARGET_HOME": str(home), "ATLAS_HOOK_HEAVY_INTERVAL_S": "0"}
    env.pop("ATLAS_HOOKS_DISABLE", None)
    return type("F", (), dict(root=root, home=home, proj=proj, env=env, now=now, tmp=tmp_path))


def call(fx, harness, payload, raw=None):
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "hook", "--harness", harness],
                       input=raw if raw is not None else json.dumps(payload), capture_output=True, text=True,
                       env=fx.env, timeout=30)
    assert r.returncode == 0 and not r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else r.stdout


def claude_transcript(fx, tokens):
    f = fx.tmp / "claude.jsonl"
    f.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "claude-test",
                 "usage": {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": tokens - 1}}}) + "\n")
    return str(f)


def codex_rollout(fx, tokens, window=1000, secondary=None):
    f = fx.tmp / "rollout.jsonl"
    p = {"type": "token_count", "info": {"last_token_usage": {"input_tokens": tokens}, "model_context_window": window}}
    if secondary is not None:
        p["rate_limits"] = {"secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": 1}}
    f.write_text(json.dumps({"type": "event_msg", "payload": p}) + "\n")
    return str(f)


def test_context_bands_fire_once_with_hysteresis(fx):
    base = {"session_id": "s1", "cwd": str(fx.proj), "hook_event_name": "PostToolUse"}
    seq = [(400, False), (550, "next milestone"), (600, False), (720, "fresh session"), (730, False),
           (900, "before compaction"), (200, False), (520, "next milestone")]                          # drop (compaction) re-arms the 50% band
    for tokens, expect in seq:
        out = call(fx, "claude", {**base, "transcript_path": claude_transcript(fx, tokens)})
        if expect:
            assert "[Atlas advisory]" in out and f"~{tokens // 10}%" in out and expect in out
        else:
            assert out == ""


def test_scoped_to_atlas_projects_and_fail_open(fx):
    out = call(fx, "claude", {"session_id": "s2", "cwd": str(fx.tmp), "hook_event_name": "PostToolUse",
                              "transcript_path": claude_transcript(fx, 990)})
    assert out == ""                                            # outside any Atlas project: silent
    assert call(fx, "codex", None, raw="{not json") == ""       # malformed input: silent, exit 0
    fx.env["ATLAS_HOOKS_DISABLE"] = "1"
    assert call(fx, "claude", {"session_id": "s3", "cwd": str(fx.proj), "hook_event_name": "PostToolUse",
                               "transcript_path": claude_transcript(fx, 990)}) == ""


def test_codex_quota_and_context_once(fx):
    pl = {"session_id": "c1", "cwd": str(fx.proj), "hook_event_name": "UserPromptSubmit",
          "transcript_path": codex_rollout(fx, 860, secondary=91)}
    out = call(fx, "codex", pl)
    assert "~86%" in out and "before compaction" in out and "weekly quota 91% used" in out
    assert call(fx, "codex", pl) == ""


def test_polling_burst_and_stale_handoff_notices_once(fx):
    t = fx.now
    job = {"job_id": "j_1", "agent": "x", "caller": "codex", "project": "demo", "status": "succeeded",
           "created_at": iso(t - timedelta(minutes=50)), "ended_at": iso(t - timedelta(minutes=40)), "duration_s": 600}
    (fx.root / "state" / "jobs" / "j_1.json").write_text(json.dumps(job))
    ev = [{"ts": iso(t - timedelta(minutes=49 - i)), "kind": "mcp.tool", "tool": "atlas_job", "caller": "codex"}
          for i in range(6)]
    ev += [{"ts": iso(t - timedelta(minutes=20 - i)), "kind": "handoff.update", "project": "demo", "by": "codex"}
           for i in range(9)]
    (fx.root / "logs" / "events-2026-12.ndjson").write_text("\n".join(json.dumps(e) for e in ev) + "\n")
    pl = {"session_id": "c2", "cwd": str(fx.proj), "hook_event_name": "PostToolUse",
          "transcript_path": codex_rollout(fx, 100)}
    out = call(fx, "codex", pl)
    assert "6 atlas_job checks" in out and "9 handoff updates" in out and "predates worker result j_1" in out
    assert call(fx, "codex", pl) == ""                          # all three debounced


def test_claude_precompact_gives_summary_instructions_only(fx):
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "hook", "--harness", "claude"],
                       input=json.dumps({"session_id": "p1", "cwd": str(fx.proj), "hook_event_name": "PreCompact"}),
                       capture_output=True, text=True, env=fx.env, timeout=30)
    assert r.returncode == 0 and r.stdout.startswith("Preserve in the summary") and "{" not in r.stdout


def test_digest_reports_missing_vs_zero(fx):
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "digest", "--json"], capture_output=True, text=True,
                       env=fx.env, timeout=30)
    rep = json.loads(r.stdout)
    p = rep["projects"][0]
    assert p["worker_runs"] == 0 and p["worker_duration_s"] is None and p["handoff_updates"] == 0
    assert "absence is not zero activity" in " ".join(rep["telemetry_notes"])


def test_frontier_only_notice_needs_long_quiet_session_and_growth(fx):
    base = {"session_id": "f1", "cwd": str(fx.proj), "hook_event_name": "PostToolUse"}
    assert call(fx, "claude", {**base, "transcript_path": claude_transcript(fx, 100)}) == ""
    sf = fx.root / "state" / "hooks" / "claude-f1.json"
    st = json.loads(sf.read_text()); st["first_seen"] -= 100 * 60; sf.write_text(json.dumps(st))   # session 100 min old
    assert call(fx, "claude", {**base, "transcript_path": claude_transcript(fx, 150)}) == ""     # growth 5%: silent
    out = call(fx, "claude", {**base, "transcript_path": claude_transcript(fx, 330)})            # growth 23%
    assert "no Atlas worker run" in out and "ignore if the work is strategic" in out
    assert call(fx, "claude", {**base, "transcript_path": claude_transcript(fx, 450)}) == ""     # cooldown


@pytest.mark.parametrize("harness,rel", [("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json")])
def test_installer_is_additive_idempotent_and_reversible(tmp_path, harness, rel):
    inst = SCRIPT.parent / "install_hooks.py"
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    other = {"hooks": [{"command": "bash 'other-agent-state.sh' session", "timeout": 10, "type": "command"}]}
    f.write_text(json.dumps({"other": "kept ✓", "hooks": {"SessionStart": [other]}}, indent=2, ensure_ascii=False))
    orig = f.read_bytes()
    env = {**os.environ, "ATLAS_TARGET_HOME": str(tmp_path), "ATLAS_HOME": str(tmp_path / "atlas")}
    run = lambda act: subprocess.run([sys.executable, "-I", str(inst), act, "--harness", harness],
                                     capture_output=True, text=True, env=env, timeout=30)
    assert run("apply").returncode == 0
    doc = json.loads(f.read_text())
    assert doc["other"] == "kept ✓" and doc["hooks"]["SessionStart"] == [other]
    assert "PostToolUse" in doc["hooks"] and "atlas_efficiency.py" in json.dumps(doc["hooks"]["PostToolUse"])
    assert "no change" in run("apply").stdout                    # idempotent
    assert run("remove").returncode == 0 and f.read_bytes() == orig


def test_the_installed_hook_names_the_home_and_runs_from_any_folder(tmp_path):
    inst = SCRIPT.parent / "install_hooks.py"
    root = tmp_path / "it's my home"
    root.mkdir()
    (tmp_path / ".codex").mkdir()
    env = {**os.environ, "ATLAS_TARGET_HOME": str(tmp_path), "ATLAS_HOME": str(root)}
    run = lambda **e: subprocess.run([sys.executable, "-I", str(inst), "apply", "--harness", "codex"], capture_output=True, text=True, env={**env, **e}, timeout=30, cwd=tmp_path)
    r = run(ATLAS_HOME="relative")
    assert r.returncode != 0 and "absolute" in r.stderr and not (tmp_path / "relative").exists()
    assert run().returncode == 0
    cmd = json.loads((tmp_path / ".codex" / "hooks.json").read_text())["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    shown = subprocess.run(["/bin/sh", "-c", "for a in " + cmd + "; do echo \"$a\"; done"], capture_output=True, text=True).stdout.splitlines()
    assert f"ATLAS_HOME={root.resolve()}" in shown and shown[0] == "/usr/bin/env"
