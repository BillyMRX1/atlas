"""Tests for atlas_core.sched.routing, worked out by hand from the specification."""
import copy

import pytest

from atlas_core.sched import routing as r

READY = {"state": "ready", "detail": "ready"}
HARNESS = {"codex": "codex", "claude": "claude", "pi-local": "pi"}


def providers():
    return {
        "codex": {"harness": "codex", "executor": "codex", "locality": "cloud",
                  "delegation_authorized": True,
                  "models": [{"id": "gpt-x"}, {"id": "gpt-y", "status": "unavailable"},
                             {"id": "legacy", "aliases": ["old"]}]},
        "claude": {"harness": "claude", "executor": "claude", "locality": "cloud",
                   "delegation_authorized": False, "models": [{"id": "opus"}]},
        "pi-local": {"harness": "pi", "executor": "pi", "locality": "local",
                     "delegation_authorized": True, "models": [{"id": "small"}]},
    }


ALL_READY = {p: dict(READY) for p in ("codex", "claude", "pi-local")}


def route(provider, model, **extra):
    return {"harness": HARNESS.get(provider, provider), "provider": provider, "model": model, **extra}


def exe(mode, routes, **extra):
    return {"mode": mode, "routes": routes, **extra}


def qblock(on_unknown="wait"):
    return {"min_remaining": {"calls": 10}, "on_unknown": on_unknown}


def qstate(state, resets=None):
    return {"state": state, "detail": state, "resets_at": resets}


def test_valid_combinations_lists_sorted_providers_with_allowed_models():
    got = r.valid_combinations(providers())
    assert [(c["provider"], c["harness"], c["models"]) for c in got] == [
        ("claude", "claude", ["opus"]), ("codex", "codex", ["gpt-x", "legacy"]),
        ("pi-local", "pi", ["small"])]


@pytest.mark.parametrize("allowlist, expected", [
    (None, ["gpt-x", "legacy"]),
    (["gpt-x", "gpt-y"], ["gpt-x"]),
    (["legacy"], ["legacy"]),
])
def test_valid_combinations_applies_allowlist_and_drops_unavailable(allowlist, expected):
    p = providers()
    if allowlist is not None:
        p["codex"]["model_allowlist"] = allowlist
    got = next(c for c in r.valid_combinations(p) if c["provider"] == "codex")
    assert got["models"] == expected


def test_route_errors_accepts_valid_route_by_alias():
    assert r.route_errors(route("codex", "old"), providers()) == []


@pytest.mark.parametrize("provider, model", [
    ("ghost", "gpt-x"),
    ("codex", "ghost"),
    ("codex", ""),
    ("codex", "inherit"),
    ("codex", "gpt-y"),
    ("codex", 7),
    ("codex", None),
])
def test_route_errors_refuses_bad_provider_or_model(provider, model):
    assert len(r.route_errors(route(provider, model), providers())) == 1


def test_route_errors_refuses_model_outside_allowlist():
    p = providers()
    p["codex"]["model_allowlist"] = ["gpt-x"]
    assert len(r.route_errors(route("codex", "legacy"), p)) == 1


def test_route_errors_lists_valid_pairs_on_harness_mismatch():
    provs = {"codex": providers()["codex"], "pi-local": providers()["pi-local"]}
    errs = r.route_errors({"harness": "claude", "provider": "codex", "model": "gpt-x"}, provs)
    assert len(errs) == 1
    assert errs[0].endswith("valid: codex/codex, pi/pi-local")


def test_execution_errors_prefixes_route_errors_with_route_number():
    errs = r.execution_errors(exe("ordered", [route("ghost", "gpt-x")]), providers())
    assert errs and all(e.startswith("route 1: ") for e in errs)


@pytest.mark.parametrize("mode, routes, expected", [
    ("fixed", [route("codex", "gpt-x")], 0),
    ("fixed", [route("codex", "gpt-x"), route("pi-local", "small")], 1),
    ("ordered", [route("codex", "gpt-x"), route("pi-local", "small")], 0),
    ("local_first", [route("pi-local", "small"), route("codex", "gpt-x")], 0),
    ("local_first", [route("codex", "gpt-x"), route("pi-local", "small")], 1),
    ("quota_aware", [dict(route("codex", "gpt-x"), quota=qblock()), route("pi-local", "small")], 0),
    ("quota_aware", [route("codex", "gpt-x"), route("pi-local", "small")], 1),
    ("ordered", [route("codex", "gpt-x"), route("codex", "gpt-x")], 1),
])
def test_execution_errors_mode_and_shape_rules(mode, routes, expected):
    assert len(r.execution_errors(exe(mode, routes), providers())) == expected


def test_choose_runs_first_ready_route_and_names_it_in_reason():
    c = r.choose(exe("ordered", [route("codex", "gpt-x"), route("pi-local", "small")]),
                 providers(), availability=ALL_READY, quota={})
    assert c.action == "run"
    assert (c.route["provider"], c.route["model"]) == ("codex", "gpt-x")
    assert "codex" in c.reason and "gpt-x" in c.reason


def test_choose_considers_routes_in_listed_order():
    availability = {**ALL_READY, "codex": {"state": "busy", "detail": "busy"}}
    c = r.choose(exe("ordered", [route("codex", "gpt-x"), route("pi-local", "small")]),
                 providers(), availability=availability, quota={})
    assert [x["index"] for x in c.considered] == [0, 1]
    assert [x["result"] for x in c.considered] == ["busy", "chosen"]
    assert {k for x in c.considered for k in x} == {"index", "provider", "model", "result", "detail"}
    assert c.route["provider"] == "pi-local"


@pytest.mark.parametrize("state, expected_action, expected_result", [
    ("ready", "run", "chosen"),
    ("busy", "wait_resources", "busy"),
    ("down", "wait_resources", "down"),
    ("refused", "fail", "refused"),
    (None, "wait_resources", "down"),
])
def test_choose_single_route_availability(state, expected_action, expected_result):
    availability = {} if state is None else {"codex": {"state": state, "detail": state}}
    c = r.choose(exe("fixed", [route("codex", "gpt-x")]), providers(),
                 availability=availability, quota={})
    assert c.action == expected_action
    assert c.considered[0]["result"] == expected_result
    assert "codex" in c.reason


def test_choose_refuses_provider_without_delegation_authorization():
    c = r.choose(exe("fixed", [route("claude", "opus")]), providers(),
                 availability=ALL_READY, quota={})
    assert c.considered[0]["result"] == "not_authorized"
    assert c.action == "fail"


def test_choose_continues_past_invalid_route():
    c = r.choose(exe("ordered", [route("ghost", "gpt-x"), route("pi-local", "small")]),
                 providers(), availability=ALL_READY, quota={})
    assert c.considered[0]["result"] == "invalid"
    assert c.action == "run" and c.route["provider"] == "pi-local"


def test_choose_fails_when_on_unavailable_is_fail():
    c = r.choose(exe("fixed", [route("codex", "gpt-x")], on_unavailable="fail"),
                 providers(), availability={"codex": {"state": "busy", "detail": "busy"}},
                 quota={})
    assert c.action == "fail"


def test_choose_runs_past_low_quota_route_to_ready_route():
    routes = [dict(route("codex", "gpt-x"), quota=qblock()), route("pi-local", "small")]
    c = r.choose(exe("quota_aware", routes), providers(), availability=ALL_READY,
                 quota={0: qstate("low", 50)})
    assert c.action == "run" and c.route["provider"] == "pi-local"


@pytest.mark.parametrize("entries, expected_retry", [
    ({0: qstate("low", 50), 1: qstate("low", 30)}, 30),
    ({0: qstate("low", None), 1: qstate("low", 40)}, 40),
    ({0: qstate("low", 70), 1: qstate("low", None)}, 70),
])
def test_choose_wait_quota_uses_earliest_known_reset(entries, expected_retry):
    routes = [dict(route("codex", "gpt-x"), quota=qblock()),
              dict(route("codex", "legacy"), quota=qblock())]
    c = r.choose(exe("quota_aware", routes), providers(), availability=ALL_READY, quota=entries)
    assert c.action == "wait_quota"
    assert c.retry_at == expected_retry
    assert {x["result"] for x in c.considered} == {"quota_low"}


def test_choose_prefers_wait_resources_over_wait_quota():
    routes = [dict(route("codex", "gpt-x"), quota=qblock()), route("pi-local", "small")]
    c = r.choose(exe("quota_aware", routes), providers(),
                 availability={"codex": {"state": "busy", "detail": "busy"}},
                 quota={0: qstate("low", 50)})
    assert c.action == "wait_resources"


@pytest.mark.parametrize("on_unknown, expected_action", [
    ("wait", "wait_quota"),
    ("next_route", "run"),
    ("fail", "fail"),
])
def test_choose_unknown_quota_follows_route_on_unknown(on_unknown, expected_action):
    routes = [dict(route("codex", "gpt-x"), quota=qblock(on_unknown)), route("pi-local", "small")]
    c = r.choose(exe("ordered", routes), providers(), availability=ALL_READY, quota={})
    assert c.considered[0]["result"] == "quota_unknown"
    assert c.action == expected_action
    if expected_action == "run":
        assert c.route["provider"] == "pi-local"
    if expected_action == "wait_quota":
        assert c.retry_at is None


def test_choose_waits_for_approval_on_unapproved_route():
    routes = [dict(route("codex", "gpt-x"), requires_approval=True), route("pi-local", "small")]
    c = r.choose(exe("ordered", routes), providers(), availability=ALL_READY, quota={},
                 approved=frozenset())
    assert c.action == "wait_approval"
    assert (c.route["provider"], c.route["model"]) == ("codex", "gpt-x")
    assert c.considered[0]["result"] == "needs_approval"


def test_choose_runs_route_with_approval_granted():
    c = r.choose(exe("fixed", [dict(route("codex", "gpt-x"), requires_approval=True)]),
                 providers(), availability=ALL_READY, quota={}, approved=frozenset({0}))
    assert c.action == "run"


def test_choose_does_not_mutate_inputs():
    execution = exe("quota_aware", [dict(route("codex", "gpt-x"), quota=qblock()),
                                    route("pi-local", "small")])
    provs = providers()
    availability = {**ALL_READY, "codex": {"state": "busy", "detail": "busy"}}
    quota = {0: qstate("ok")}
    before = copy.deepcopy((execution, provs, availability, quota))
    r.choose(execution, provs, availability=availability, quota=quota,
             approved=frozenset({1}))
    assert (execution, provs, availability, quota) == before


def test_choice_is_frozen():
    c = r.Choice(action="run", route=None, reason="x", considered=[])
    with pytest.raises(AttributeError):
        c.action = "fail"
