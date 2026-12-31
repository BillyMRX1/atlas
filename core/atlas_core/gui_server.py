"""Optional local management GUI: a thin HTTP layer over atlas_core.api.

Security model:
* binds 127.0.0.1 only; refuses to start on any other address
* per-launch random session token, exchanged once via /login for an
  HttpOnly SameSite=Strict cookie
* Host header must be the loopback host:port (DNS-rebinding defence)
* every mutation: same Origin + CSRF header token + JSON body; no CORS headers
* strict CSP (self only, no inline script), nosniff, no-referrer, no-store
* no arbitrary path/shell endpoints; inputs validated server-side by api.*
* mutations only *stage* plans; apply needs confirm=true and reviewed_id == id
* no GUI state: every response is read from the filesystem through api.*
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import socket
import sys
import threading
import webbrowser
from typing import Any, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from . import api, gui_scheduler
from .errors import AtlasError
from .paths import REPO_ROOT
from .redact import redact_obj

STATIC = REPO_ROOT / "gui" / "static"
MAX_BODY = 1_000_000
SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CHANGE_ID = re.compile(r"^[0-9a-f]{16}$")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")


TOKEN_TTL_S = 600          # the printed login URL works once, within 10 minutes
SESSION_TTL_S = 12 * 3600   # then the browser session lasts at most 12 hours


class Guard:
    def __init__(self, port: int, token: str | None = None):
        import time as _t
        self.port = port
        self.token = token or secrets.token_urlsafe(32)
        self.token_used = False
        self.token_expires = _t.time() + TOKEN_TTL_S
        self.session = secrets.token_urlsafe(32)
        self.session_expires = 0.0
        self.csrf = secrets.token_urlsafe(32)
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{h}" for h in self.hosts}


def _security_headers(resp: Response) -> Response:
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return resp


def _err(status: int, msg: str, code: str = "error", **extra) -> JSONResponse:
    return _security_headers(JSONResponse({"error": msg, "code": code, **extra}, status_code=status))


def build_app(guard: Guard) -> Starlette:
    def authed(req: Request) -> bool:
        import time as _t
        c = req.cookies.get("atlas_session", "")
        return bool(c) and _t.time() < guard.session_expires and hmac.compare_digest(c, guard.session)

    def host_ok(req: Request) -> bool:
        return req.headers.get("host", "") in guard.hosts

    def endpoint(fn: Callable, mutate: bool = False):
        async def handler(req: Request):
            if not host_ok(req):
                return _err(421, "unexpected Host header", "bad_host")
            if not authed(req):
                return _err(401, "not authenticated: open the URL printed by `atlas gui`", "unauthenticated")
            body: dict[str, Any] = {}
            if mutate:
                if req.headers.get("origin") not in guard.origins:
                    return _err(403, "cross-origin request refused", "bad_origin")
                tok = req.headers.get("x-atlas-csrf", "")
                if not tok or not hmac.compare_digest(tok, guard.csrf):
                    return _err(403, "missing or invalid CSRF token", "csrf")
                if not req.headers.get("content-type", "").startswith("application/json"):
                    return _err(415, "JSON body required", "content_type")
                raw = await req.body()
                if len(raw) > MAX_BODY:
                    return _err(413, "body too large", "too_large")
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    return _err(400, "invalid JSON", "bad_json")
                if not isinstance(body, dict):
                    return _err(400, "JSON object required", "bad_json")
            for k, v in req.path_params.items():
                pat = CHANGE_ID if k == "change_id" else SLUG
                if k == "backup_id":
                    pat = re.compile(r"^[0-9A-Za-z_-]{1,80}$")
                if k == "job_id":
                    pat = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
                pat = gui_scheduler.PATTERNS.get(k, pat)
                if not pat.match(str(v)):
                    return _err(400, f"invalid {k}", "bad_param")
            try:
                data = fn(req, body)
            except AtlasError as e:
                return _err(400, str(e), e.code, **{k: v for k, v in e.details.items() if isinstance(v, (str, int, list))})
            except (KeyError, TypeError, ValueError) as e:
                return _err(400, f"bad request: {e}", "bad_request")
            return _security_headers(JSONResponse(data))
        return handler

    def q(req: Request, name: str, default=None):
        return req.query_params.get(name, default)

    def pp(req: Request, name: str) -> str:
        return req.path_params[name]

    def b(body: dict, name: str, typ=str, required=True, default=None):
        if name not in body:
            if required:
                raise ValueError(f"'{name}' required")
            return default
        v = body[name]
        if typ is not None and v is not None and not isinstance(v, typ):
            raise ValueError(f"'{name}' must be {typ.__name__}")
        return v

    def files_arg(body: dict) -> dict | None:
        f = body.get("files")
        if f is None:
            return None
        if not isinstance(f, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in f.items()):
            raise ValueError("'files' must map relative paths to text")
        return f

    # ---- reads
    R = [
        ("/api/session", lambda r, _: {"csrf": guard.csrf, "bind": "127.0.0.1", "port": guard.port}),
        ("/api/status", lambda r, _: api.status()),
        ("/api/harnesses", lambda r, _: api.harnesses()),
        ("/api/import/{harness}", lambda r, _: api.import_inventory(pp(r, "harness"))),
        ("/api/skills", lambda r, _: api.list_skills()),
        ("/api/skills/{skill}", lambda r, _: api.get_skill(pp(r, "skill"), full=True)),
        ("/api/mcp", lambda r, _: api.list_mcp()),
        ("/api/tools", lambda r, _: api.list_tools()),
        ("/api/models", lambda r, _: api.list_models()),
        ("/api/worker-policy", lambda r, _: api.get_worker_policy(q(r, "caller"), q(r, "cwd"))),
        ("/api/agents", lambda r, _: redact_obj(api.list_agents())),
        ("/api/agents/drafts/{slug}", lambda r, _: redact_obj(
            api.get_agent(pp(r, "slug"), with_instructions=True, draft=True))),
        ("/api/agents/{slug}", lambda r, _: redact_obj(
            api.get_agent(pp(r, "slug"), with_instructions=True))),
        ("/api/agents/{slug}/versions", lambda r, _: api.agent_versions(pp(r, "slug"))),
        ("/api/agents/{slug}/validation", lambda r, _: api.validate_agent(pp(r, "slug"))),
        ("/api/changes", lambda r, _: api.list_changes(q(r, "status"))),
        ("/api/changes/{change_id}", lambda r, _: api.preview_change(pp(r, "change_id"))),
        ("/api/backups", lambda r, _: api.list_backups()),
        ("/api/events", lambda r, _: api.events(int(q(r, "limit", 200)), q(r, "kind"), q(r, "status"))),
        ("/api/jobs", lambda r, _: api.list_jobs(int(q(r, "limit", 50)))),
        ("/api/jobs/{job_id}", lambda r, _: api.job(pp(r, "job_id"))),
    ]
    # ---- mutations (stage only, except apply/cancel/discard/validate)
    M = [
        ("/api/agents/drafts", lambda r, x: api.create_draft(
            b(x, "slug"), name=b(x, "name", required=False), description=b(x, "description", required=False),
            files=files_arg(x), from_agent=b(x, "from_agent", required=False), origin="gui",
            overwrite=bool(b(x, "overwrite", bool, False, False)))),
        ("/api/agents/drafts/{slug}/files", lambda r, x: api.update_draft(pp(r, "slug"), files_arg(x) or {})),
        ("/api/agents/drafts/{slug}/validate", lambda r, x: api.validate_draft(pp(r, "slug"))),
        ("/api/agents/drafts/{slug}/discard", lambda r, x: api.discard_draft(pp(r, "slug"))),
        ("/api/agents/{slug}/stage", lambda r, x: api.stage_agent(
            pp(r, "slug"), activate=bool(b(x, "activate", bool, False, True)), origin="gui")),
        ("/api/agents/{slug}/state", lambda r, x: api.stage_agent_state(pp(r, "slug"), b(x, "state"), origin="gui")),
        ("/api/agents/{slug}/delete", lambda r, x: api.stage_agent_delete(pp(r, "slug"))),
        ("/api/agents/{slug}/rollback", lambda r, x: api.draft_from_version(
            pp(r, "slug"), int(b(x, "version", int)), origin="gui", overwrite=b(x, "overwrite", bool, False, False) is True)),
        ("/api/skills/import", lambda r, x: api.stage_skill_import(b(x, "path"), b(x, "id", required=False))),
        ("/api/skills/{skill}/enabled", lambda r, x: api.stage_skill_enabled(pp(r, "skill"), bool(b(x, "enabled", bool)))),
        ("/api/mcp/{name}/upsert", lambda r, x: api.stage_mcp_upsert(
            pp(r, "name"), b(x, "spec", dict), preserve_env_refs=True)),
        ("/api/mcp/{name}/enabled", lambda r, x: api.stage_mcp_enabled(pp(r, "name"), b(x, "enabled", bool))),
        ("/api/mcp/{name}/remove", lambda r, x: api.stage_mcp_remove(pp(r, "name"))),
        ("/api/install", lambda r, x: api.stage_install(b(x, "harnesses", list, False), b(x, "components", list, False))),
        ("/api/sync", lambda r, x: api.stage_sync()),
        ("/api/uninstall", lambda r, x: api.stage_uninstall(b(x, "harnesses", list, False))),
        ("/api/resolve", lambda r, x: api.resolve(agent=b(x, "agent", required=False), provider=b(x, "provider", required=False),
                                                   model=b(x, "model", required=False), caller=None,
                                                   mode=b(x, "mode", required=False, default="run"))),
        ("/api/run", lambda r, x: _gui_run(x, b)),
        ("/api/changes/{change_id}/apply", lambda r, x: _gui_apply(pp(r, "change_id"), x)),
        ("/api/changes/{change_id}/discard", lambda r, x: api.discard_change(pp(r, "change_id"))),
        ("/api/backups/{backup_id}/restore", lambda r, x: api.stage_restore(pp(r, "backup_id"))),
        ("/api/jobs/{job_id}/cancel", lambda r, x: api.cancel(pp(r, "job_id"))),
    ]

    more_reads, more_mutations = gui_scheduler.routes(q, pp, b)
    R += more_reads
    M += more_mutations

    async def login(req: Request):
        if not host_ok(req):
            return _err(421, "unexpected Host header", "bad_host")
        import time as _t
        tok = req.query_params.get("token", "")
        if (not tok or guard.token_used or _t.time() > guard.token_expires
                or not hmac.compare_digest(tok, guard.token)):
            return _security_headers(PlainTextResponse(
                "Invalid, expired or already-used token. Restart `atlas gui` for a new one-time URL.", 401))
        guard.token_used = True                       # single use 
        guard.session = secrets.token_urlsafe(32)     # fresh session id per login
        guard.session_expires = _t.time() + SESSION_TTL_S
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie("atlas_session", guard.session, httponly=True, samesite="strict", path="/",
                        max_age=SESSION_TTL_S)
        return _security_headers(resp)

    async def static(req: Request):
        if not host_ok(req):
            return _err(421, "unexpected Host header", "bad_host")
        rel = req.path_params.get("path") or "index.html"
        if not re.match(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", rel) or ".." in rel:
            return _err(404, "not found")
        f = (STATIC / rel).resolve()
        if not str(f).startswith(str(STATIC.resolve())) or not f.is_file():
            f = STATIC / "index.html"  # client-side routes
            if not f.is_file():
                return _security_headers(PlainTextResponse("GUI assets not built", 503))
        if not authed(req) and f.name == "index.html":
            return _security_headers(PlainTextResponse(
                "Atlas GUI is local and private. Open the URL printed by `atlas gui` (it contains a one-time token).", 401))
        return _security_headers(FileResponse(f))

    routes = [Route("/login", login)]
    routes += [Route(p, endpoint(fn), methods=["GET"]) for p, fn in R]
    routes += [Route(p, endpoint(fn, mutate=True), methods=["POST"]) for p, fn in M]
    routes += [Route("/", static), Route("/{path:path}", static, methods=["GET"])]
    return Starlette(routes=routes)


def _gui_apply(change_id: str, body: dict) -> dict:
    if body.get("confirm") is not True:
        raise AtlasError("explicit confirmation required", "confirm_required")
    if body.get("reviewed_id") != change_id:
        raise AtlasError("approval must reference the exact reviewed plan id", "stale")
    return api.apply_change(change_id, channel="gui", reviewed_id=change_id)


def _gui_run(body: dict, b) -> dict:
    """Synthetic test runs from the GUI: provider must be explicit (the GUI is not a
    harness, so there is nothing to inherit) and the owner must confirm."""
    if body.get("confirm") is not True:
        raise AtlasError("explicit confirmation required to start a run", "confirm_required")
    provider = b(body, "provider")
    return api.run(b(body, "agent", required=False), b(body, "task"), cwd=b(body, "cwd"), provider=provider,
                   model=b(body, "model", required=False), caller=None, readonly=True, wait=False)


def free_port(preferred: int | None) -> int:
    for port in ([preferred] if preferred else []) + [0]:
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            return s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("no free loopback port")


def _make_server(guard: Guard, url: str, open_browser: bool):
    """The address is announced, and the browser opened, only once the server really listens."""
    import uvicorn

    class _ReadyServer(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started:
                print(f"Atlas GUI (local only, Ctrl+C to stop): {url}", flush=True)
                if open_browser:
                    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    return _ReadyServer(uvicorn.Config(build_app(guard), host="127.0.0.1", port=guard.port, log_level="warning",
                                       server_header=False, proxy_headers=False, forwarded_allow_ips=""))


def serve(port: int | None = None, open_browser: bool = True) -> None:
    from . import config
    pol = config.policy(api.P())
    bind = (pol.get("gui") or {}).get("bind", "127.0.0.1")
    if bind not in ("127.0.0.1",):
        raise SystemExit("refusing to bind the GUI to a non-loopback address")
    port = free_port(port or (pol.get("gui") or {}).get("port"))
    guard = Guard(port)
    url = f"http://127.0.0.1:{port}/login?token={guard.token}"
    server = _make_server(guard, url, open_browser)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(3)
