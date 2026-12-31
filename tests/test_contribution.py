"""Contribution ledger: honest append-only accounting. Unobserved data stays unknown."""
import json
import stat

import pytest

from atlas_core import contribution as c

PROJECT = "synthetic-project"


def _reg(task_id, **extra):
    return {"event_type": "task_registered", "task_id": task_id, **extra}


def _attempt(task_id, **extra):
    return {"event_type": "attempt_recorded", "task_id": task_id, "local": True, **extra}


def _accept(task_id, **extra):
    return {"event_type": "acceptance_recorded", "task_id": task_id, **extra}


# --------------------------------------------------------------------------- append / load


def test_append_creates_private_dir_and_file(tmp_path):
    event = _reg("t1", estimated_effort_weight=2.0)
    rec = c.append_event(tmp_path, PROJECT, event)
    assert rec["event_type"] == "task_registered" and rec["task_id"] == "t1"
    assert "recorded_at" in rec

    path = c.ledger_path(tmp_path, PROJECT)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    events = c.load_events(tmp_path, PROJECT)
    assert len(events) == 1 and events[0]["task_id"] == "t1"
    # one compact JSON line per event
    assert len(path.read_text().strip().splitlines()) == 1


def test_load_events_absent_ledger_is_empty(tmp_path):
    assert c.load_events(tmp_path, PROJECT) == []


@pytest.mark.parametrize("event_type", [None, "", "registered", "TASK_REGISTERED", 42])
def test_invalid_event_type_rejected(tmp_path, event_type):
    event = _reg("t1")
    event["event_type"] = event_type
    with pytest.raises(c.ContributionError) as exc:
        c.append_event(tmp_path, PROJECT, event)
    assert exc.value.code == "invalid"


@pytest.mark.parametrize("task_id", [None, "", "   ", 42, ["t1"]])
def test_invalid_task_id_rejected(tmp_path, task_id):
    event = _reg("placeholder")
    event["task_id"] = task_id
    with pytest.raises(c.ContributionError) as exc:
        c.append_event(tmp_path, PROJECT, event)
    assert exc.value.code == "invalid"


def test_non_dict_event_rejected(tmp_path):
    with pytest.raises(c.ContributionError) as exc:
        c.append_event(tmp_path, PROJECT, ["task_registered"])
    assert exc.value.code == "invalid"


@pytest.mark.parametrize("bad_key", ["prompt", "api_key", "secret", "lease_token", "bearer", "raw_prompt", "password"])
def test_sensitive_keys_rejected_at_top_level(tmp_path, bad_key):
    event = _reg("t1")
    event[bad_key] = "sk-pretend-secret"
    with pytest.raises(c.ContributionError) as exc:
        c.append_event(tmp_path, PROJECT, event)
    assert exc.value.code == "sensitive_field"


def test_sensitive_keys_rejected_when_nested(tmp_path):
    event = _reg("t1", meta={"notes": [{"api_key": "x"}]})
    with pytest.raises(c.ContributionError) as exc:
        c.append_event(tmp_path, PROJECT, event)
    assert exc.value.code == "sensitive_field"
    assert c.load_events(tmp_path, PROJECT) == []  # nothing was written


def test_token_usage_metadata_keys_are_allowed(tmp_path):
    event = _attempt("t1", input_tokens=120, output_tokens=30, tokens_observed=True)
    rec = c.append_event(tmp_path, PROJECT, event)
    assert rec["input_tokens"] == 120 and rec["output_tokens"] == 30
    assert rec["tokens_observed"] is True
    assert len(c.load_events(tmp_path, PROJECT)) == 1


def test_symlinked_ledger_file_is_refused_on_append(tmp_path):
    path = c.ledger_path(tmp_path, PROJECT)
    path.parent.mkdir(parents=True)
    target = tmp_path / "somewhere-else.jsonl"
    target.write_text("")
    path.symlink_to(target)
    with pytest.raises(c.ContributionError) as exc:
        c.append_event(tmp_path, PROJECT, _reg("t1"))
    assert exc.value.code == "symlink"
    assert target.read_text() == ""  # the target was never touched


def test_symlinked_ledger_file_is_refused_on_load(tmp_path):
    path = c.ledger_path(tmp_path, PROJECT)
    path.parent.mkdir(parents=True)
    target = tmp_path / "somewhere-else.jsonl"
    target.write_text("")
    path.symlink_to(target)
    with pytest.raises(c.ContributionError) as exc:
        c.load_events(tmp_path, PROJECT)
    assert exc.value.code == "symlink"


def test_load_events_filters_by_revision(tmp_path):
    c.append_event(tmp_path, PROJECT, _reg("t1", revision="r1"))
    c.append_event(tmp_path, PROJECT, _reg("t2", revision="r2"))
    c.append_event(tmp_path, PROJECT, _reg("t3"))  # no revision: excluded by any filter
    assert len(c.load_events(tmp_path, PROJECT)) == 3
    assert [e["task_id"] for e in c.load_events(tmp_path, PROJECT, revision="r2")] == ["t2"]
    assert c.load_events(tmp_path, PROJECT, revision="r9") == []


def test_load_events_skips_blank_lines_and_reports_corruption(tmp_path):
    c.append_event(tmp_path, PROJECT, _reg("t1"))
    path = c.ledger_path(tmp_path, PROJECT)
    path.write_text(path.read_text() + "\n\n")
    assert len(c.load_events(tmp_path, PROJECT)) == 1
    path.write_text("not json\n")
    with pytest.raises(c.ContributionError) as exc:
        c.load_events(tmp_path, PROJECT)
    assert exc.value.code == "corrupt_entry"
    path.write_text("[1, 2]\n")
    with pytest.raises(c.ContributionError) as exc:
        c.load_events(tmp_path, PROJECT)
    assert exc.value.code == "corrupt_entry"


# --------------------------------------------------------------------------- summarize


def test_initial_weight_frozen_and_duplicate_registration_cannot_mutate():
    events = [
        _reg("t1", estimated_effort_weight=3.0),
        _reg("t1", estimated_effort_weight=100.0),  # duplicate: must not move the frozen estimate
    ]
    s = c.summarize(events, project=PROJECT)
    task = s["tasks"]["t1"]
    assert task["estimated_effort_weight"] == 3.0
    assert task["effective_weight"] == 3.0
    assert task["scope_changes"] == 0 and s["scope_changes"] == 0


def test_explicit_scope_change_updates_effective_weight():
    events = [
        _reg("t1", estimated_effort_weight=3.0),
        {"event_type": "scope_change", "task_id": "t1", "effective_weight": 8.0},
    ]
    s = c.summarize(events)
    task = s["tasks"]["t1"]
    assert task["effective_weight"] == 8.0
    assert task["estimated_effort_weight"] == 3.0  # the frozen original stays visible
    assert task["scope_changes"] == 1 and s["scope_changes"] == 1


def test_retries_attach_to_original_task_without_inflating_deliverables():
    events = [
        _reg("t1", estimated_effort_weight=1.0),
        _attempt("t1", generated_artifacts=["a.py"]),
        _attempt("t1", generated_artifacts=["a.py", "b.py"]),  # retry of the SAME task id
    ]
    s = c.summarize(events)
    assert s["A_jobs"]["attempted"] == 1
    assert s["A_jobs"]["total_retries"] == 1
    assert s["A_jobs"]["unique_deliverables"] == 2  # union {a.py, b.py}, not 3
    assert len(s["tasks"]) == 1
    assert s["tasks"]["t1"]["retries"] == 1


def test_partial_acceptance_counts_half_weight():
    events = [
        _reg("t1", estimated_effort_weight=4.0),
        _attempt("t1", process_status="succeeded"),
        _accept("t1", accepted_fraction=0.5),  # final_acceptance derived as partially_accepted
    ]
    s = c.summarize(events)
    assert s["tasks"]["t1"]["final_acceptance"] == "partially_accepted"
    assert s["C_accepted_local_implementation"]["accepted_weight"] == 2.0
    assert s["C_accepted_local_implementation"]["partially_accepted_count"] == 1
    # Execution and acceptance are separate measurements (defect 4.1 fix): the process
    # succeeded even though the deliverable was only partially accepted.
    assert s["A_jobs"]["succeeded"] == 1
    assert s["execution"]["processes_succeeded"] == 1
    assert s["deliverables"]["partially_accepted_deliverables"] == 1


def test_lead_takeover_stays_in_accepted_eligible_denominator():
    events = [
        _reg("t1", estimated_effort_weight=2.0),
        _attempt("t1", eligibility="eligible"),
        _accept("t1", final_acceptance="accepted"),
        _reg("t2", estimated_effort_weight=2.0),
        _attempt("t2", eligibility="eligible"),
        {"event_type": "lead_takeover", "task_id": "t2", "takeover_reason": "stale migration"},
    ]
    s = c.summarize(events)
    d = s["D_accepted_eligible_workload"]
    assert d["measurable"] is True
    assert d["total_eligible_weight"] == 4.0  # the taken-over task is still in scope
    assert d["accepted_local_eligible_weight"] == 2.0  # takeover earns no local credit
    assert d["ratio"] == 0.5
    assert s["F_frontier_lead_work"]["takeover_tasks"] == 1


def test_unobserved_tokens_and_cost_stay_none_despite_wall_time():
    events = [
        _reg("t1"),
        _attempt("t1", execution_s=120.5, queue_s=10.0),
    ]
    s = c.summarize(events)
    assert s["B_local_execution_time_s"] == 120.5  # wall time is reported as-is...
    h = s["H_observed_usage_and_cost"]
    assert h["tokens_observed"] is False
    assert h["cost_observed"] is False
    assert h["input_tokens"] is None
    assert h["output_tokens"] is None
    assert h["cost_usd"] is None  # ...and never converted into tokens or dollars
    assert "wall time" in h["note"]


def test_observed_tokens_and_cost_sum_across_attempts():
    events = [
        _reg("t1"),
        _attempt("t1", input_tokens=100, output_tokens=50, cost_usd=0.01),
        _attempt("t1", input_tokens=200, output_tokens=100, cost_usd=0.02),
    ]
    s = c.summarize(events)
    h = s["H_observed_usage_and_cost"]
    assert h["tokens_observed"] is True and h["cost_observed"] is True
    assert h["input_tokens"] == 300 and h["output_tokens"] == 150
    assert h["cost_usd"] == pytest.approx(0.03)


def test_summarize_echoes_project_and_revision():
    s = c.summarize([_reg("t1")], project=PROJECT, revision="r1")
    assert s["project"] == PROJECT and s["revision"] == "r1"


# --------------------------------------------------------------------------- historical fixture


def _long_project_events():
    """The shape of a long project's history, without names: NO weights, NO observed tokens/cost.

    15 tasks: 8 local writes (accepted), 5 local QA (3 partial, 2 rejected), 1 blocked
    lead_only launch, 1 lead takeover. Attempts carry explicit process outcomes so execution
    and acceptance can be measured separately.
    Returns (events, per-task local durations).
    """
    events: list[dict] = []
    durations: dict[str, float] = {}

    def attempt(tid, secs, artifact=None, eligibility="eligible", process_status="succeeded"):
        durations[tid] = durations.get(tid, 0.0) + secs
        event = _attempt(tid, execution_s=secs, eligibility=eligibility, process_status=process_status)
        if artifact is not None:
            event["generated_artifacts"] = [artifact]
        events.append(event)

    for i in range(8):  # R4.0-R4.7: local writes, accepted
        tid, art = f"r4.{i:02d}", f"src/feature_{i}.py"
        events.append(_reg(tid))
        attempt(tid, 600.0 + 60.0 * i, art)
        events.append(_accept(tid, final_acceptance="accepted", accepted_fraction=1.0, accepted_artifacts=[art]))

    for i in range(5):  # R5.0-R5.4: local QA, 3 partially accepted, 2 rejected
        tid, art = f"r5.{i:02d}", f"qa/qa_report_{i}.md"
        events.append(_reg(tid))
        attempt(tid, 240.0 + 30.0 * i, art)
        if i < 3:
            events.append(_accept(tid, final_acceptance="partially_accepted", accepted_fraction=0.5, accepted_artifacts=[art]))
        else:
            events.append(_accept(tid, final_acceptance="rejected"))

    events.append(_reg("r5-blocked"))  # blocked launch: lead_only, never ran, never accepted
    attempt("r5-blocked", 45.0, eligibility="lead_only", process_status="blocked")

    events.append(_reg("r5-takeover"))  # lead took over an eligible task mid-flight
    attempt("r5-takeover", 150.0, "src/hotfix.py")
    events.append({"event_type": "lead_takeover", "task_id": "r5-takeover", "takeover_reason": "stale schema migration"})

    return events, durations


def test_a_long_project_without_weights_stays_honest():
    events, durations = _long_project_events()
    assert len({e["task_id"] for e in events}) == 15
    s = c.summarize(events, project="long-project")

    a = s["A_jobs"]
    assert a["attempted"] == 15  # every task recorded at least one attempt
    # EXECUTION (defect 4.1 fix): 14 processes ran successfully; 1 launch was blocked.
    # The two rejected QA passes were successful PROCESSES whose OUTPUTS were rejected —
    # acceptance never feeds execution counts.
    assert a["succeeded"] == 14
    assert a["failed"] == 0
    assert a["blocked"] == 1  # the lead_only launch
    assert a["unique_deliverables"] == 14  # 8 writes + 5 QA + 1 takeover hotfix
    assert a["total_retries"] == 0

    # ACCEPTANCE is a separate measurement.
    dl = s["deliverables"]
    assert dl["accepted_deliverables"] == 8
    assert dl["partially_accepted_deliverables"] == 3
    assert dl["rejected_deliverables"] == 2
    assert dl["pending_acceptance"] == 1  # the takeover task ran but was never accepted

    assert s["B_local_execution_time_s"] == round(sum(durations.values()), 2)

    # No weights were ever recorded: whole-project and eligible-workload math is unmeasurable.
    assert all(t["estimated_effort_weight"] is None for t in s["tasks"].values())
    assert s["D_accepted_eligible_workload"]["measurable"] is False
    assert s["D_accepted_eligible_workload"]["ratio"] is None
    assert s["E_whole_project_contribution"]["measurable"] is False
    assert s["E_whole_project_contribution"]["ratio"] is None

    # No usage metadata was ever recorded: unknown stays unknown, never derived from wall time.
    h = s["H_observed_usage_and_cost"]
    assert h["tokens_observed"] is False
    assert h["cost_observed"] is False
    assert h["input_tokens"] is None and h["output_tokens"] is None and h["cost_usd"] is None

    # The rendered report must not invent percentages or dollars for this history.
    md = c.render_markdown(s)
    assert "unmeasurable" in md and "unobserved" in md
    assert "%" not in md and "$" not in md


# --------------------------------------------------------------------------- render


def test_render_markdown_flags_absent_data_without_fabrication():
    summary = c.summarize([_reg("t1")], project="demo")
    md = c.render_markdown(summary)
    assert md.startswith("# Contribution summary")
    assert "unmeasurable" in md  # D/E have no weights
    assert "unobserved" in md  # usage/cost were never observed
    assert "%" not in md
    assert "$" not in md
