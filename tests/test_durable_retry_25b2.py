"""durable-retry and context-lifecycle regressions.

Deterministic fixtures and mock run/verify functions only; no real workers are launched.
"""
import hashlib
import json

import pytest

from atlas_core import context_bundle as cb
from atlas_core import verify_loop


def _run_fn_factory(results):
    """A mock run_fn returning queued results; each call consumes one."""
    calls = []

    def run_fn(*args, **kwargs):
        calls.append(kwargs.get("loop_id") or args)
        return results[min(len(calls) - 1, len(results) - 1)]
    run_fn.calls = calls
    return run_fn


_OK_JOB = {"status": "succeeded", "exit_code": 0, "job_id": "j_ok"}
_FAIL_JOB = {"status": "failed", "exit_code": 1, "job_id": "j_fail"}
_PASS_VERIFY = lambda *a: {"status": "passed", "steps": [{"id": "s", "status": "passed"}]}  # noqa: E731
_FAIL_VERIFY = lambda *a: {"status": "tests_failed", "steps": [{"id": "s", "status": "failed", "rc": 1}]}  # noqa: E731


# --------------------------------------------------------------------------- durable retry


def test_budget_is_persisted_before_the_first_launch(tmp_path):
    seen = {}

    def run_fn(*args, **kwargs):
        # mid-flight: the loop record (with its budget) must already exist on disk
        recs = list((tmp_path / "loops").glob("l_*.json"))
        seen["records_during_run"] = len(recs)
        seen["budget_persisted"] = bool(recs) and "budget" in json.loads(recs[0].read_text())
        return dict(_OK_JOB)

    verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                         project_root=".", profile_id="p", profile={}, max_repairs=2,
                         run_fn=run_fn, verify_fn=_PASS_VERIFY)
    assert seen["records_during_run"] == 1
    assert seen["budget_persisted"] is True


def test_interrupted_mid_execution_requires_reconciliation_never_auto_replay(tmp_path):
    def exploding_run_fn(*args, **kwargs):
        raise RuntimeError("planner interrupted")

    with pytest.raises(RuntimeError):
        verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                             project_root=".", profile_id="p", profile={}, max_repairs=2,
                             run_fn=exploding_run_fn, verify_fn=_PASS_VERIFY)
    rec = json.loads(next((tmp_path / "loops").glob("l_*.json")).read_text())
    assert rec.get("pending_attempt") is not None
    loop_id = rec["loop_id"]

    calls = []
    result = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                  project_root=".", profile_id="p", profile={}, max_repairs=2,
                                  run_fn=lambda *a, **k: calls.append(1) or dict(_OK_JOB),
                                  verify_fn=_PASS_VERIFY, resume_loop_id=loop_id)
    assert result["stop_reason"] == "reconciliation_required"
    assert calls == []  # the uncertain execution is never replayed automatically


def test_resume_after_worker_failure_continues_one_effective_budget(tmp_path):
    run_fn = _run_fn_factory([dict(_FAIL_JOB), dict(_OK_JOB)])
    first = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                 project_root=".", profile_id="p", profile={}, max_repairs=2,
                                 run_fn=run_fn, verify_fn=_FAIL_VERIFY)
    assert first["stop_reason"] == "worker_failed"
    assert len(first["attempts"]) == 1
    assert first["budget"]["attempts_used"] == 1
    loop_id = first["loop_id"]

    # resume with a generous max_repairs: the PERSISTED budget bounds it, not the new argument
    second = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                  project_root=".", profile_id="p", profile={}, max_repairs=9,
                                  run_fn=run_fn, verify_fn=_PASS_VERIFY, resume_loop_id=loop_id)
    assert second["stop_reason"] == "passed"
    assert len(second["attempts"]) == 2
    assert second["budget"]["attempts_used"] == 2  # never reset, never multiplied


def test_resume_never_grants_extra_attempts_when_budget_exhausted(tmp_path):
    run_fn = _run_fn_factory([dict(_FAIL_JOB)])
    first = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                 project_root=".", profile_id="p", profile={}, max_repairs=1,
                                 run_fn=run_fn, verify_fn=_FAIL_VERIFY)
    assert first["stop_reason"] == "worker_failed"
    loop_id = first["loop_id"]
    calls = []
    second = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                  project_root=".", profile_id="p", profile={}, max_repairs=99,
                                  run_fn=lambda *a, **k: calls.append(1) or dict(_FAIL_JOB),
                                  verify_fn=_FAIL_VERIFY, resume_loop_id=loop_id)
    # budget max_attempts=2, one already used -> exactly one more attempt is allowed
    assert calls and len(calls) <= 1
    assert second["budget"]["attempts_used"] <= 2


def test_resume_of_completed_loop_does_not_rerun(tmp_path):
    run_fn = _run_fn_factory([dict(_OK_JOB)])
    first = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                 project_root=".", profile_id="p", profile={}, max_repairs=2,
                                 run_fn=run_fn, verify_fn=_PASS_VERIFY)
    assert first["stop_reason"] == "passed"
    calls_before = len(run_fn.calls)
    again = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                 project_root=".", profile_id="p", profile={}, max_repairs=2,
                                 run_fn=run_fn, verify_fn=_PASS_VERIFY, resume_loop_id=first["loop_id"])
    assert len(run_fn.calls) == calls_before  # nothing re-executed
    assert "not resumed" in again.get("resume_note", "")


def test_resume_missing_loop_record_is_an_error(tmp_path):
    with pytest.raises(ValueError):
        verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                             project_root=".", profile_id="p", profile={}, max_repairs=1,
                             run_fn=lambda *a, **k: dict(_OK_JOB), verify_fn=_PASS_VERIFY,
                             resume_loop_id="l_doesnotexist")


def test_legacy_record_without_budget_reconstructs_honestly(tmp_path):
    loops = tmp_path / "loops"
    loops.mkdir()
    legacy = {"loop_id": "l_legacy", "agent": "a", "project": None, "profile": "p", "cwd": ".",
              "caller": None, "max_repairs": 2, "stop_reason": "worker_failed",
              "attempts": [{"attempt": 0, "job_id": "j0"}, {"attempt": 1, "job_id": "j1"}],
              "started_at": "x"}
    (loops / "l_legacy.json").write_text(json.dumps(legacy))
    run_fn = _run_fn_factory([dict(_OK_JOB)])
    result = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id=None,
                                  project_root=".", profile_id="p", profile={}, max_repairs=2,
                                  run_fn=run_fn, verify_fn=_PASS_VERIFY, resume_loop_id="l_legacy")
    assert result["budget"]["attempts_used"] == 3  # 2 reconstructed + 1 new, never less
    assert len(result["attempts"]) == 3
    assert result["stop_reason"] == "passed"


# --------------------------------------------------------------------------- context lifecycle


def _item(path, text="hello"):
    return {"path": path, "kind": "skill", "id": "s1", "text": text,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def _materialize(tmp_path, items, **manifest_kw):
    job = tmp_path / "job1"
    job.mkdir()
    return cb.materialize(job, {"progressive_items": items}, job_id="j1", agent="a", **manifest_kw)


def test_unicode_reference_paths_are_rejected_by_the_security_boundary(tmp_path):
    """The context path boundary is deliberately ASCII-only; unicode names fail honestly."""
    with pytest.raises(cb.ContextBundleError) as ei:
        _materialize(tmp_path, [_item("référence/データ.md")])
    assert ei.value.code == "invalid_path"
    assert not (tmp_path / "job1" / "context").exists()  # nothing half-built left behind


def test_non_text_context_items_are_rejected(tmp_path):
    item = _item("notes.md")
    item["text"] = b"\x00\x01binary"
    with pytest.raises(cb.ContextBundleError) as ei:
        _materialize(tmp_path, [item])
    assert ei.value.code == "invalid"


def test_non_serialisable_manifest_is_rejected_not_crashed(tmp_path):
    with pytest.raises(cb.ContextBundleError) as ei:
        _materialize(tmp_path, [_item("notes.md")],
                     manifest_data={"items": {1, 2, 3}})  # a set is not JSON-serialisable
    assert ei.value.code == "invalid_manifest"
    assert not (tmp_path / "job1" / "context").exists()


def test_cleanup_removes_once_and_refuses_a_linked_context(tmp_path):
    _materialize(tmp_path, [_item("notes.md")])
    assert cb.cleanup(tmp_path / "job1") is True and not (tmp_path / "job1" / "context").exists()
    assert cb.cleanup(tmp_path / "job1") is False  # honest False the second time
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "job1" / "context").symlink_to(outside, target_is_directory=True)
    with pytest.raises(cb.ContextBundleError) as ei:
        cb.cleanup(tmp_path / "job1")
    assert ei.value.code == "symlink" and outside.is_dir()
