"""Quota readings from the OpenUsage helper. Expected values worked out by hand, not from the implementation."""
import inspect
import json
from datetime import datetime, timezone

import pytest

from atlas_core.sched.quota import (DEFAULT_POOLS, HELPER, Fixture, OpenUsage, Reading,
                                    QuotaError, evaluate, parse, pools_for)

MISSING = object()

def epoch(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())

NOW = epoch("2030-01-16T14:00:00.000Z")
FUTURE = epoch("2030-01-16T17:10:00.000Z")

def res(**kw):
    r = {"kind": "consumption", "unit": "percent", "limit": 100, "remaining": 42,
         "resetsAt": "2030-01-16T17:10:00.000Z"}
    return {**r, **kw}

def doc(prov=None, resources=None, schema="openusage.limits.v2"):
    p = {"displayName": "person@example.com", "plan": "Pro", "stale": False,
         "fetchedAt": "2030-01-16T14:35:45.000Z", "expiresAt": "2030-01-16T14:45:45.000Z",
         "resources": {"rateLimitResets": {"available": 0, "kind": "balance", "unit": "resets"},
                       "session": res(), "weekly": res(remaining=40)}}
    for k, v in (prov or {}).items():
        p.pop(k, None) if v is MISSING else p.update({k: v})
    if resources is not None:
        p["resources"] = resources
    return json.dumps({"schema": schema, "providers": {"claude@a1": p}})

def reading(ref="claude@a1", pool="session", remaining=50.0, resets=None, status="fresh"):
    return Reading(provider=ref.split("@")[0], account_ref=ref, pool=pool, remaining=remaining,
                   resets_at=resets, fetched_at=NOW, expires_at=NOW + 3600, status=status)

def script(tmp_path, body):
    p = tmp_path / "helper.sh"
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)
    return str(p)

def ev(rs, **kw):
    kw.setdefault("provider", "claude")
    kw.setdefault("model", "x")
    return evaluate(rs, **kw)

def test_reading_is_frozen():
    with pytest.raises(AttributeError):
        reading().provider = "x"

def test_constants():
    assert HELPER == "/Applications/OpenUsage.app/Contents/Helpers/openusage"
    p = inspect.signature(OpenUsage.__init__).parameters
    assert (p["helper"].default, p["timeout"].default) == (HELPER, 10.0)

def test_parse_reads_fresh_consumption_pools():
    out = parse(doc(), NOW)
    assert [r.pool for r in out] == ["session", "weekly"]
    assert (out[0].provider, out[0].account_ref, out[0].status) == ("claude", "claude@a1", "fresh")
    assert out[0].remaining == 42 and out[0].resets_at == FUTURE
    assert out[0].fetched_at == epoch("2030-01-16T14:35:45.000Z")
    assert out[0].expires_at == epoch("2030-01-16T14:45:45.000Z")

@pytest.mark.parametrize("rem", [0, 100, 42.5])
def test_parse_accepts_remaining_in_bounds(rem):
    out = parse(doc(resources={"session": res(remaining=rem)}), NOW)
    assert out[0].status == "fresh" and out[0].remaining == rem

@pytest.mark.parametrize("prov", [{"stale": True}, {"expiresAt": MISSING}, {"expiresAt": "2030-01-16T13:00:00.000Z"}])
def test_parse_stale_from_provider_flags(prov):
    assert [r.status for r in parse(doc(prov=prov), NOW)] == ["stale", "stale"]

def test_parse_stale_when_resets_passed():
    out = parse(doc(resources={"session": res(resetsAt="2030-01-16T13:00:00.000Z")}), NOW)
    assert out[0].status == "stale"

def test_parse_missing_resets_at_is_fresh():
    r = {k: v for k, v in res().items() if k != "resetsAt"}
    out = parse(doc(resources={"session": r}), NOW)
    assert out[0].status == "fresh" and out[0].resets_at is None

@pytest.mark.parametrize("kw", [{"unit": "tokens"}, {"limit": 50}])
def test_parse_unknown_unit_or_limit(kw):
    assert parse(doc(resources={"session": res(**kw)}), NOW)[0].status == "unknown"

@pytest.mark.parametrize("rem", [MISSING, True, float("nan"), "42", -1, 101])
def test_parse_unknown_bad_remaining(rem):
    r = {k: v for k, v in res().items() if k != "remaining"}
    if rem is not MISSING:
        r["remaining"] = rem
    out = parse(doc(resources={"session": r}), NOW)
    assert out[0].status == "unknown" and out[0].remaining is None

@pytest.mark.parametrize("payload", [
    "not json",
    json.dumps({"schema": "openusage.limits.v1", "providers": {}}),
    json.dumps({"schema": "openusage.limits.v2", "providers": []}),
])
def test_parse_invalid_input_raises_quota_error_which_is_value_error(payload):
    with pytest.raises(QuotaError) as excinfo: parse(payload, NOW)
    assert isinstance(excinfo.value, ValueError)

def test_parse_errors_do_not_leak_provider_data():
    payload = json.dumps({"schema": "openusage.limits.v2", "providers":
                          {"claude@a1": {"displayName": "person@example.com", "secretToken": "tok-abc"}}})
    with pytest.raises(QuotaError) as excinfo: parse(payload, NOW)
    assert "person@example.com" not in str(excinfo.value) and "tok-abc" not in str(excinfo.value)

def test_openusage_parses_helper_output(tmp_path):
    readings, problem = OpenUsage(script(tmp_path, "echo '" + doc() + "'")).read(NOW)
    assert problem is None and [r.pool for r in readings] == ["session", "weekly"]
    assert readings[0].status == "fresh"

@pytest.mark.parametrize("body", ["exit 3", "sleep 5", "echo '{{{'"])
def test_openusage_any_problem_gives_no_readings(tmp_path, body):
    readings, problem = OpenUsage(script(tmp_path, body), timeout=0.05).read(NOW)
    assert readings == [] and problem

def test_openusage_missing_helper_gives_no_readings(tmp_path):
    readings, problem = OpenUsage(str(tmp_path / "nope")).read(NOW)
    assert readings == [] and isinstance(problem, str) and problem

def test_openusage_problem_reason_does_not_leak_output(tmp_path):
    readings, problem = OpenUsage(script(tmp_path, "echo helper-secret; exit 3")).read(NOW)
    assert readings == [] and "helper-secret" not in problem

def test_openusage_output_over_limit_is_a_problem(tmp_path):
    body = "head -c 1100000 /dev/zero | tr '\\0' 'x'; echo '" + doc() + "'"
    readings, problem = OpenUsage(script(tmp_path, body)).read(NOW)
    assert readings == [] and problem

def test_openusage_env_has_only_home_and_path(tmp_path):
    env_file = tmp_path / "env.txt"
    h = script(tmp_path, "env > '" + str(env_file) + "'; echo '" + doc() + "'")
    OpenUsage(h).read(NOW)
    lines = env_file.read_text().splitlines()
    keys = {line.split("=", 1)[0] for line in lines if "=" in line}
    assert keys - {"PWD", "SHLVL", "_"} <= {"HOME", "PATH"} and "PATH=/usr/bin:/bin" in lines      # the shell itself adds those three

def test_fixture_returns_what_it_was_given():
    rs = [reading()]
    assert Fixture(rs).read(NOW) == (rs, None)
    assert Fixture([], "helper gone").read(NOW) == ([], "helper gone")

def test_pools_for_first_matching_rule_wins():
    m = {"claude": [{"models": ["sonnet*"], "pools": ["a"]}, {"models": ["*"], "pools": ["b"]}]}
    assert pools_for(m, "claude", "sonnet4") == ("a",)

def test_pools_for_matches_lower_cased_model():
    m = {"claude": [{"models": ["opus*"], "pools": ["a"]}]}
    assert pools_for(m, "claude", "Opus-4") == ("a",)

def test_pools_for_none_when_nothing_matches():
    m = {"claude": [{"models": ["opus*"], "pools": ["a"]}]}
    assert pools_for(m, "claude", "gpt") is None

@pytest.mark.parametrize("provider,model,expected", [
    ("claude", "x-sonnet", ("session", "weekly", "sonnet")),
    ("claude", "x-opus", ("session", "weekly")),
    ("codex", "gpt-spark", ("spark", "sparkWeekly")),
    ("codex", "gpt-5", ("session", "weekly")),
    ("antigravity", "gemini-2", ("geminiSession", "geminiWeekly")),
    ("antigravity", "claude-x", ("nonGeminiSession", "nonGeminiWeekly")),
])
def test_default_pools(provider, model, expected):
    assert pools_for(DEFAULT_POOLS, provider, model) == expected

def test_evaluate_ok_when_all_at_or_above_thresholds():
    rs = [reading(pool="session"), reading(pool="weekly", remaining=30.0)]
    assert ev(rs, min_remaining={"session": 30, "weekly": 30})["state"] == "ok"

def test_evaluate_low_detail_names_pool_and_omits_account_ref():
    rs = [reading(pool="session", remaining=90.0), reading(pool="weekly", remaining=28.0, resets=FUTURE)]
    out = ev(rs, min_remaining={"session": 30, "weekly": 30})
    assert out["state"] == "low" and "weekly" in out["detail"] and "28" in out["detail"] and "30" in out["detail"]
    assert "claude@a1" not in out["detail"] and out["resets_at"] == FUTURE

@pytest.mark.parametrize("session,weekly,expected", [
    ((10.0, FUTURE + 100), (20.0, FUTURE), FUTURE + 100), ((10.0, None), (90.0, FUTURE), None),
    ((90.0, FUTURE), (20.0, FUTURE), FUTURE)])
def test_evaluate_low_resets_at_is_latest_of_low_pools(session, weekly, expected):
    rs = [reading(pool="session", remaining=session[0], resets=session[1]),
          reading(pool="weekly", remaining=weekly[0], resets=weekly[1])]
    out = ev(rs, min_remaining={"session": 30, "weekly": 30})
    assert out["state"] == "low" and out["resets_at"] == expected

@pytest.mark.parametrize("rs", [[], [reading(ref="claude@a1"), reading(ref="claude@a2")]])
def test_evaluate_unknown_when_account_is_missing_or_ambiguous(rs):
    assert ev(rs, min_remaining={"session": 10})["state"] == "unknown"

def test_evaluate_accounts_selects_the_chosen_ref():
    rs = [reading(ref="claude@a1", remaining=5.0), reading(ref="claude@a2"), reading(ref="claude@a2", pool="weekly")]
    assert ev(rs, min_remaining={"session": 30, "weekly": 30}, accounts={"claude": "claude@a2"})["state"] == "ok"

def test_evaluate_unknown_for_unmapped_model():
    rs = [reading(ref="other@a1")]
    assert ev(rs, provider="other", min_remaining={})["state"] == "unknown"

@pytest.mark.parametrize("weekly", [None, reading(pool="weekly", remaining=90.0, status="stale")])
def test_evaluate_unknown_when_checked_pool_missing_or_not_fresh(weekly):
    rs = [reading(pool="session", remaining=90.0)] + ([weekly] if weekly else [])
    assert ev(rs, min_remaining={"session": 30, "weekly": 30})["state"] == "unknown"

def test_evaluate_low_even_if_other_pools_unknown():
    rs = [reading(pool="session", remaining=10.0, resets=FUTURE),
          reading(pool="weekly", remaining=90.0, status="stale")]
    assert ev(rs, min_remaining={"session": 30, "weekly": 30})["state"] == "low"

def test_evaluate_unthresholded_pool_with_zero_is_low():
    rs = [reading(pool="session", remaining=0.0), reading(pool="weekly", remaining=50.0)]
    assert ev(rs, min_remaining={"weekly": 30})["state"] == "low"

@pytest.mark.parametrize("pools,have,expected", [
    (["session", "weekly", "sonnet"], ["session", "weekly"], "ok"),
    (["session", "weekly", "sonnet"], ["weekly"], "unknown"),
    (["session", "weekly", "sonnet"], ["session"], "unknown")])
def test_evaluate_missing_mapped_pool_rule(pools, have, expected):
    m = {"claude": [{"models": ["*"], "pools": pools}]}
    rs = [reading(pool=p) for p in have]
    out = ev(rs, min_remaining={"weekly": 30}, mapping=m)
    assert out["state"] == expected
def test_several_accounts_are_unknown_until_the_owner_names_one():
    rs = [reading(ref=f"claude@{a}", pool=p, remaining=90.0) for a in "ab" for p in ("session", "weekly")]
    assert ev(rs, min_remaining={"weekly": 1})["state"] == "unknown"
    assert ev(rs, min_remaining={"weekly": 1}, accounts={"claude": "claude@b"})["state"] == "ok"
    assert ev(rs, min_remaining={"weekly": 1}, accounts={"claude": "claude@gone"})["state"] == "unknown"

def test_output_of_a_failed_helper_is_not_used(tmp_path):
    readings, problem = OpenUsage(script(tmp_path, "echo '" + doc() + "'; exit 4")).read(NOW)
    assert readings == [] and "4" in problem
