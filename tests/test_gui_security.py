"""GUI HTTP layer: loopback auth, Host/Origin, CSRF, approval binding, no secrets."""
import pytest
from starlette.testclient import TestClient


@pytest.fixture
def gui(atlas_env):
    from atlas_core.gui_server import Guard, build_app
    g = Guard(port=7999)
    c = TestClient(build_app(g), base_url="http://127.0.0.1:7999")
    return g, c


def login(g, c):
    r = c.get(f"/login?token={g.token}", follow_redirects=False)
    assert r.status_code == 303
    return {"origin": "http://127.0.0.1:7999", "x-atlas-csrf": g.csrf, "content-type": "application/json"}


def test_requires_token_and_cookie(gui):
    g, c = gui
    assert c.get("/api/status").status_code == 401
    assert c.get("/login?token=wrong", follow_redirects=False).status_code == 401
    login(g, c)
    r = c.get("/api/status")
    assert r.status_code == 200 and r.json()["global_default_model"] is None
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert "access-control-allow-origin" not in r.headers


def test_login_token_is_single_use(gui):
    g, c = gui
    login(g, c)
    from starlette.testclient import TestClient
    other = TestClient(c.app, base_url="http://127.0.0.1:7999")
    assert other.get(f"/login?token={g.token}", follow_redirects=False).status_code == 401
    assert other.get("/api/status").status_code == 401


def test_dns_rebinding_host_rejected(gui):
    g, c = gui
    login(g, c)
    assert c.get("/api/status", headers={"host": "evil.example:7999"}).status_code == 421


def test_mutation_needs_origin_and_csrf(gui):
    g, c = gui
    h = login(g, c)
    body = {"slug": "fixture-g", "description": "x"}
    assert c.post("/api/agents/drafts", json=body, headers={**h, "origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/agents/drafts", json=body, headers={**h, "x-atlas-csrf": "nope"}).status_code == 403
    no_csrf = {k: v for k, v in h.items() if k != "x-atlas-csrf"}
    assert c.post("/api/agents/drafts", json=body, headers=no_csrf).status_code == 403
    assert c.post("/api/agents/drafts", json=body, headers=h).status_code == 200


def test_edit_preserves_masked_mcp_references(gui, atlas_env):
    import yaml

    g, c = gui
    h = login(g, c)
    registry = {"schema_version": 1, "servers": {"fixture": {
        "transport": "stdio", "command": "/usr/bin/true", "env_refs": {"API_TOKEN": "env:ATLAS_FIXTURE"}
    }}}
    atlas_env.mcp_registry.write_text(yaml.safe_dump(registry))
    assert "ATLAS_FIXTURE" not in c.get("/api/mcp").text
    plan = c.post("/api/mcp/fixture/upsert", json={"spec": {
        "transport": "stdio", "command": "/usr/bin/true", "description": "updated"
    }}, headers=h).json()
    pid = plan["id"]
    response = c.post(f"/api/changes/{pid}/apply", json={"confirm": True, "reviewed_id": pid}, headers=h)
    assert response.status_code == 200
    actual = yaml.safe_load(atlas_env.mcp_registry.read_text())["servers"]["fixture"]
    assert actual["env_refs"] == {"API_TOKEN": "env:ATLAS_FIXTURE"}
    assert actual["description"] == "updated"


def test_apply_bound_to_reviewed_plan_and_confirmation(gui):
    g, c = gui
    h = login(g, c)
    c.post("/api/agents/drafts", json={"slug": "fixture-g", "description": "x"}, headers=h)
    plan = c.post("/api/agents/fixture-g/stage", json={}, headers=h).json()
    pid = plan["id"]
    assert c.post(f"/api/changes/{pid}/apply", json={"reviewed_id": pid}, headers=h).json()["code"] == "confirm_required"
    assert c.post(f"/api/changes/{pid}/apply", json={"confirm": True, "reviewed_id": "0" * 16}, headers=h).json()["code"] == "stale"
    r = c.post(f"/api/changes/{pid}/apply", json={"confirm": True, "reviewed_id": pid}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "applied"
    assert c.get("/api/agents/fixture-g").json()["invokable"]


def test_direct_api_cannot_bypass_backend_policy(gui, atlas_env):
    """Hidden buttons are not access control: the backend still refuses."""
    g, c = gui
    h = login(g, c)
    c.post("/api/agents/drafts", json={"slug": "fixture-g", "description": "x",
                                       "files": {"../../escape.md": "x"}}, headers=h)
    assert not (atlas_env.root.parent / "escape.md").exists()
    r = c.post("/api/agents/drafts/fixture-g/files", json={"files": {"/etc/x": "y"}}, headers=h)
    assert r.status_code == 400
    r = c.post("/api/run", json={"task": "x", "cwd": str(atlas_env.home), "provider": "codex"}, headers=h)
    assert r.json()["code"] == "confirm_required"
    r = c.get("/api/changes/../../etc/passwd")
    assert r.status_code != 200 or "root:" not in r.text   # never serves files outside gui/static
    assert c.get("/api/changes/not-a-plan-id").json()["code"] == "bad_param"


def test_no_secret_values_in_mcp_listing(gui, atlas_env):
    g, c = gui
    h = login(g, c)
    spec = {"transport": "stdio", "command": "/bin/echo", "exposure": "gateway",
            "env_refs": {"API_TOKEN": "env:SOME_TOKEN"}, "description": "token=ATLAS_DUMMY_SECRET_q1w2e3"}
    plan = c.post("/api/mcp/dummy/upsert", json={"spec": spec}, headers=h).json()
    assert plan["requires_owner_approval"]
    c.post(f"/api/changes/{plan['id']}/apply", json={"confirm": True, "reviewed_id": plan["id"]}, headers=h)
    text = c.get("/api/mcp").text
    assert "ATLAS_DUMMY_SECRET" not in text and "SOME_TOKEN" not in text


def test_browser_opens_only_after_server_listens(atlas_env, monkeypatch):
    import threading
    from atlas_core import gui_server
    port = gui_server.free_port(0)
    guard = gui_server.Guard(port)
    url = f"http://127.0.0.1:{port}/login?token={guard.token}"
    server = gui_server._make_server(guard, url, open_browser=True)
    opened, seen = threading.Event(), {}

    def spy(target):
        seen.update(url=target, started=server.started,
                    bound=[s.getsockname() for srv in getattr(server, "servers", []) for s in (srv.sockets or [])])
        opened.set()
        server.should_exit = True
        return True
    monkeypatch.setattr(gui_server.webbrowser, "open", spy)
    server.run()
    assert opened.wait(timeout=2.0)
    assert seen["url"] == url and seen["started"] is True and ("127.0.0.1", port) in seen["bound"]
