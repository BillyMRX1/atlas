"""GUI end-to-end (HTTP level): static assets, the endpoints the frontend calls,
and the create-agent wizard's API sequence, all against the disposable fixture.

The browser-level check (keyboard walk-through, screenshots) is done separately
against a temp Atlas root; this file keeps the contract the frontend relies on.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

STATIC = Path(__file__).resolve().parents[1] / "gui" / "static"
JS_FILES = sorted(STATIC.rglob("*.js"))


@pytest.fixture
def gui(atlas_env):
    from atlas_core.gui_server import Guard, build_app
    g = Guard(port=7998)
    c = TestClient(build_app(g), base_url="http://127.0.0.1:7998")
    return g, c


def login(g, c):
    r = c.get(f"/login?token={g.token}", follow_redirects=False)
    assert r.status_code == 303
    csrf = c.get("/api/session").json()["csrf"]
    return {"origin": "http://127.0.0.1:7998", "x-atlas-csrf": csrf, "content-type": "application/json"}


# --------------------------------------------------------------- YAML port
# Python port of gui/static/yaml.js (kept in lockstep; test_js_yaml_matches_port
# runs the real JS with node when available and compares byte-for-byte).
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _unsafe(n: int) -> bool:
    return 0x7F <= n <= 0x9F or n in (0x2028, 0x2029, 0xFEFF, 0xFFFE, 0xFFFF)


def y_quote(s) -> str:
    j = json.dumps(str(s), ensure_ascii=False)
    return "".join(f"\\u{ord(ch):04x}" if _unsafe(ord(ch)) else ch for ch in j)


def _scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return y_quote(v)


def _emit(v, indent: int, out: list[str]) -> None:
    pad = " " * indent
    if isinstance(v, dict):
        for k, val in v.items():
            if val is None and k.startswith("_"):
                continue
            assert KEY_RE.match(k), k
            if isinstance(val, (dict, list)) and val:
                out.append(f"{pad}{k}:")
                _emit(val, indent + 2, out)
            else:
                out.append(f"{pad}{k}: " + ("{}" if isinstance(val, dict) else "[]" if isinstance(val, list) else _scalar(val)))
    elif isinstance(v, list):
        for item in v:
            if isinstance(item, dict) and item:
                sub: list[str] = []
                _emit(item, indent + 2, sub)
                sub[0] = f"{pad}- {sub[0][indent + 2:]}"
                out.extend(sub)
            else:
                out.append(f"{pad}- " + ("{}" if isinstance(item, dict) else "[]" if isinstance(item, list) else _scalar(item)))
    else:
        out.append(pad + _scalar(v))


def to_yaml(obj) -> str:
    out: list[str] = []
    _emit(obj, 0, out)
    return "\n".join(out) + "\n"


TRICKY = 'Reviews "screens": a #1 tool; yes/no/on\n  - not a list line sep \u0085 café \U0001F600 \\ end'


def wizard_profile(slug: str, skills: list[str], description: str = TRICKY) -> dict:
    """Mirror of buildProfile() in pages/wizard.js for a blank draft."""
    return {
        "schema_version": 1, "id": slug, "name": "Fixture Wizard Agent: v1", "description": description,
        "category": "design", "tags": ["design", "a11y"], "scope": {"availability": "global"},
        "instructions": "AGENT.md", "skills": skills, "private_skills": [], "requirements": ["vision"],
        "execution": {"provider": "inherit", "model": "inherit", "allow_provider_override": True,
                      "allow_model_override": True, "allowed_providers": [], "automatic_fallback": False,
                      "sandbox_required": True, "timeout_seconds": 600, "max_delegation_depth": 1, "max_concurrency": 1},
        "permissions": {"project_scope": "invocation_authorized", "filesystem": "read_only", "network": "none",
                        "mcp_tools": [], "tools": [], "external_destinations": []},
    }


def test_yaml_port_roundtrips_through_pyyaml():
    prof = wizard_profile("fixture-x", ["atlas"])
    prof["permissions"]["mcp_tools"] = [{"tool": "srv.read", "access": "allow"}, {"tool": "srv.*", "access": "deny"}]
    prof["empty_obj"] = {}
    text = to_yaml(prof)
    assert yaml.safe_load(text) == prof


def test_js_yaml_matches_port():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed; the Python port is still exercised")
    prof = wizard_profile("fixture-x", ["atlas", "other-skill"])
    prof["permissions"]["mcp_tools"] = [{"tool": "srv.read", "access": "allow"}]
    script = ("import { toYaml } from " + json.dumps((STATIC / "yaml.js").as_uri()) + ";"
              "let d='';process.stdin.on('data',c=>d+=c);process.stdin.on('end',()=>process.stdout.write(toYaml(JSON.parse(d))));")
    r = subprocess.run([node, "--input-type=module", "-e", script], input=json.dumps(prof), capture_output=True,
                       text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert r.stdout == to_yaml(prof)
    assert yaml.safe_load(r.stdout) == prof


# ----------------------------------------------------------- static assets
def test_index_requires_session_and_assets_have_csp(gui):
    g, c = gui
    assert c.get("/").status_code == 401
    assert c.get("/agents/whatever").status_code == 401       # client routes fall back to index
    login(g, c)
    r = c.get("/")
    assert r.status_code == 200
    html = r.text
    assert '<script type="module" src="/app.js"></script>' in html
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script> is forbidden by CSP"
    assert "style=" not in html and "<style" not in html
    for path, ctype in [("/app.js", "javascript"), ("/app.css", "text/css"), ("/lib.js", "javascript"),
                        ("/review.js", "javascript"), ("/yaml.js", "javascript"), ("/pages/wizard.js", "javascript")]:
        a = c.get(path)
        assert a.status_code == 200, path
        assert ctype in a.headers["content-type"], (path, a.headers["content-type"])
        assert "default-src 'self'" in a.headers["content-security-policy"]
        assert "script-src 'self'" in a.headers["content-security-policy"]
        assert a.headers["x-content-type-options"] == "nosniff"


def test_frontend_uses_no_unsafe_dom_or_external_assets():
    banned = ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setTimeout(\"",
              "javascript:"]
    assert JS_FILES, "no frontend modules found"
    for f in JS_FILES + [STATIC / "app.css", STATIC / "index.html"]:
        text = f.read_text(encoding="utf-8")
        for b in banned:
            assert b not in text, f"{f.name} contains {b}"
        urls = [u for u in re.findall(r"https?://[^\s\"'`)]+", text) if not u.startswith("http://www.w3.org/2000/svg")]
        assert not urls, f"{f.name} references external URLs {urls}"
        if f.suffix == ".js":
            assert ".style." not in text and "setAttribute(\"style\"" not in text, f"{f.name} sets inline styles (CSP style-src 'self')"
    assert "@import" not in (STATIC / "app.css").read_text()


# ------------------------------------------------- endpoints the app reads
def _api_get_templates() -> set[str]:
    found = set()
    for f in JS_FILES:
        for m in re.finditer(r"\bget\(\s*[`\"](/api/[^`\"]+)[`\"]", f.read_text(encoding="utf-8")):
            found.add(m.group(1))
    return found


def _fill(tpl: str, ctx: dict) -> str | None:
    if tpl.startswith(("/api/jobs/", "/api/schedules/$", "/api/executions/", "/api/executions?")):
        return None  # no job or schedule exists in the fixture (test_sched_surfaces.py covers the schedule routes)
    rules = [("/api/agents/drafts/", ctx["slug"]), ("/api/agents/", ctx["slug"]), ("/api/skills/", "atlas"), ("/api/import/", ctx["harness"]),
             ("/api/changes/", ctx["change"])]
    out = tpl
    for prefix, val in rules:
        if out.startswith(prefix):
            out = prefix + re.sub(r"^\$\{[^}]+\}", val, out[len(prefix):])
    out = re.sub(r"\?\$\{[^}]+\}", "?limit=200&kind=change.applied", out)
    assert "${" not in out, f"unhandled template {tpl}"
    return out


def test_every_get_endpoint_used_by_the_app_returns_200(gui):
    g, c = gui
    h = login(g, c)
    # make the fixture non-empty: one applied agent and one pending plan
    assert c.post("/api/agents/drafts", json={"slug": "fixture-read", "description": "x"}, headers=h).status_code == 200
    pid = c.post("/api/agents/fixture-read/stage", json={}, headers=h).json()["id"]
    assert c.post(f"/api/changes/{pid}/apply", json={"confirm": True, "reviewed_id": pid}, headers=h).status_code == 200
    pending = c.post("/api/agents/fixture-read/state", json={"state": "disabled"}, headers=h).json()["id"]
    assert c.post("/api/agents/drafts", json={"slug": "fixture-read", "from_agent": "fixture-read"}, headers=h).status_code == 200
    harness = c.get("/api/harnesses").json()[0]["id"]
    templates = _api_get_templates()
    assert {"/api/status", "/api/harnesses", "/api/skills", "/api/agents", "/api/models", "/api/mcp", "/api/tools",
            "/api/backups", "/api/jobs?limit=50", "/api/session"} <= templates, templates
    checked = 0
    for tpl in sorted(templates):
        path = _fill(tpl, {"slug": "fixture-read", "harness": harness, "change": pending})
        if path is None:
            continue
        r = c.get(path)
        assert r.status_code == 200, (tpl, path, r.text[:300])
        checked += 1
    assert checked >= 15
    # shapes the pages depend on
    st = c.get("/api/status").json()
    assert st["global_default_model"] is None and "code_mode" in st["policy"]
    assert c.get(f"/api/changes/{pending}").json()["diff"] is not None
    assert c.get("/api/session").json()["bind"] == "127.0.0.1"


# ------------------------------------------------- wizard API sequence
def test_wizard_sequence_with_validation_failure_and_recovery(gui, atlas_env):
    g, c = gui
    h = login(g, c)
    slug = "fixture-wizard"
    assert c.get("/api/agents").json() == []                       # real empty state
    # step 1: draft created when leaving Identity
    r = c.post("/api/agents/drafts", json={"slug": slug, "name": "Fixture Wizard Agent: v1", "description": "draft"}, headers=h)
    assert r.status_code == 200, r.text
    draft = c.get(f"/api/agents/{slug}").json()
    assert draft["status"] == "draft" and draft["instructions_text"]
    agent_md = draft["instructions_text"] + "\nExtra line from the wizard.\n"
    # steps 2-4 saved with a missing skill reference -> validation fails with a fix hint
    bad = {"profile.yaml": to_yaml(wizard_profile(slug, ["atlas", "missing-skill"])), "AGENT.md": agent_md}
    assert c.post(f"/api/agents/drafts/{slug}/files", json={"files": bad}, headers=h).status_code == 200
    rep = c.post(f"/api/agents/drafts/{slug}/validate", json={}, headers=h).json()
    assert rep["ok"] is False
    fail = [x for x in rep["checks"] if x["status"] == "fail"]
    assert [x["id"] for x in fail] == ["skills.shared"] and fail[0]["fix"]
    staged = c.post(f"/api/agents/{slug}/stage", json={"activate": True}, headers=h)
    assert staged.status_code == 400                                 # activation blocked, draft preserved
    assert any(a["slug"] == slug and a["status"] == "draft" for a in c.get("/api/agents").json())
    # recovery: fix the reference, re-save, re-validate
    good = {"profile.yaml": to_yaml(wizard_profile(slug, ["atlas"])), "AGENT.md": agent_md}
    assert c.post(f"/api/agents/drafts/{slug}/files", json={"files": good}, headers=h).status_code == 200
    rep = c.post(f"/api/agents/drafts/{slug}/validate", json={}, headers=h).json()
    assert rep["ok"] is True, [x for x in rep["checks"] if x["status"] != "pass"]
    # step 6: stage -> preview -> apply bound to the reviewed id
    plan = c.post(f"/api/agents/{slug}/stage", json={"activate": True}, headers=h).json()
    pv = c.get(f"/api/changes/{plan['id']}").json()
    assert pv["status"] == "pending" and not pv["stale"] and "+++" in pv["diff"]
    r = c.post(f"/api/changes/{plan['id']}/apply", json={"confirm": True, "reviewed_id": plan["id"]}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "applied"
    a = c.get(f"/api/agents/{slug}").json()
    assert a["status"] == "active" and a["version"] == 1 and a["invokable"]
    assert a["profile"]["description"] == TRICKY                      # YAML quoting survived the round trip
    assert a["profile"]["name"] == "Fixture Wizard Agent: v1"
    assert (atlas_env.root / "agents" / slug / "profile.yaml").is_file()
    # detail-page reads
    assert c.get(f"/api/agents/{slug}/validation").json()["ok"] is True
    assert [v["version"] for v in c.get(f"/api/agents/{slug}/versions").json()] == [1]
    res = c.post("/api/resolve", json={"agent": slug, "provider": "codex", "mode": "run"}, headers=h).json()
    assert "errors" in res and res["global_default_model"] is None
    # lifecycle: disable -> review -> apply
    p2 = c.post(f"/api/agents/{slug}/state", json={"state": "disabled"}, headers=h).json()
    assert c.post(f"/api/changes/{p2['id']}/apply", json={"confirm": True, "reviewed_id": p2["id"]}, headers=h).status_code == 200
    assert c.get(f"/api/agents/{slug}").json()["status"] == "disabled"
    # edit: draft from the agent itself (what the Edit button sends)
    r = c.post("/api/agents/drafts", json={"slug": slug, "from_agent": slug, "overwrite": True}, headers=h)
    assert r.status_code == 200, r.text
    assert any(x["slug"] == slug and x["status"] == "draft" for x in c.get("/api/agents").json())
    edited = f"{agent_md}\nPersisted draft-only edit.\n"
    assert c.post(f"/api/agents/drafts/{slug}/files", json={"files": {"AGENT.md": edited}}, headers=h).status_code == 200
    assert c.get(f"/api/agents/drafts/{slug}").json()["instructions_text"] == edited
    assert c.get(f"/api/agents/{slug}").json()["instructions_text"] == agent_md
