"""GUI HTTP routes for schedules: a thin table of (path, handler) pairs over
atlas_core.sched.service, in the same style as gui_server's R and M lists."""
from __future__ import annotations

import re

import yaml

from .errors import AtlasError
from .redact import redact_obj
from .sched import service

PATTERNS: dict[str, re.Pattern] = {
    "sid": re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$"),
    "xid": re.compile(r"^x_[0-9a-f]{16}$"),
    "aid": re.compile(r"^a_[0-9a-f]{16}$"),
}


def routes(q, pp, b) -> tuple[list, list]:
    reads = [
        ("/api/scheduler/status", lambda r, _: service.status()),
        ("/api/scheduler/doctor", lambda r, _: service.doctor()),
        ("/api/schedules", lambda r, _: service.list_schedules()),
        ("/api/schedules/options", lambda r, _: service.options()),
        ("/api/schedules/{sid}", lambda r, _: redact_obj(service.show(pp(r, "sid")))),
        ("/api/quota", lambda r, _: service.quota()),
        ("/api/executions", lambda r, _: service.executions(
            q(r, "sid"), q(r, "state"), int(q(r, "limit", 50)), int(q(r, "offset", 0)))),
        ("/api/executions/{xid}", lambda r, _: redact_obj(service.execution(pp(r, "xid")))),
        ("/api/executions/{xid}/artifacts/{aid}", lambda r, _: redact_obj(service.artifact(
            pp(r, "xid"), pp(r, "aid"), _name(q(r, "name")),
            int(q(r, "offset", 0)), int(q(r, "limit", 20000))))),
        ("/api/approvals", lambda r, _: service.approvals()),
        ("/api/inbox", lambda r, _: service.inbox(unread_only=q(r, "unread") == "1")),
    ]
    mutations = [
        ("/api/schedules/validate", lambda r, x: service.validate(_definition(x, b))),
        ("/api/schedules/stage", lambda r, x: service.stage_save(
            _definition(x, b), bool(b(x, "activate", bool, False, False)))),
        ("/api/schedules/{sid}/enable", lambda r, _: service.stage_enable(pp(r, "sid"))),
        ("/api/schedules/{sid}/delete", lambda r, _: service.stage_delete(pp(r, "sid"))),
        ("/api/schedules/{sid}/disable", lambda r, _: service.disable(pp(r, "sid"))),
        ("/api/schedules/{sid}/pause", lambda r, _: service.pause(pp(r, "sid"))),
        ("/api/schedules/{sid}/resume", lambda r, _: service.resume(pp(r, "sid"))),
        ("/api/schedules/{sid}/run", lambda r, x: _run(pp(r, "sid"), x)),
        ("/api/executions/{xid}/cancel", lambda r, _: service.cancel(pp(r, "xid"))),
        ("/api/executions/{xid}/approve", lambda r, x: service.stage_approval(
            pp(r, "xid"), b(x, "route", int, False, None))),
        ("/api/executions/{xid}/reject", lambda r, _: service.reject(pp(r, "xid"))),
        ("/api/inbox/read", lambda r, x: service.mark_read(b(x, "key", str, False, None))),
        ("/api/quota/refresh", lambda r, _: service.quota(refresh=True)),
    ]
    return reads, mutations


def _definition(body: dict, b) -> dict:
    """A definition as an object, or as the YAML text of the editor."""
    if "text" not in body:
        return b(body, "definition", dict)
    text = b(body, "text", str)
    if len(text) > 200_000:
        raise AtlasError("the definition is too long", "too_large")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise AtlasError("this is not valid YAML" + (f" (line {mark.line + 1})" if mark else ""), "invalid") from None
    if not isinstance(data, dict):
        raise AtlasError("a schedule is a list of settings like 'id: my-job'", "invalid")
    return data


def _name(name) -> str:
    if not isinstance(name, str) or not name:
        raise AtlasError("query parameter 'name' required", "bad_request")
    return name


def _run(sid: str, body: dict) -> dict:
    if body.get("confirm") is not True:
        raise AtlasError("explicit confirmation required", "confirm_required")
    return service.run_now(sid, owner=False, inputs=body.get("inputs"))
