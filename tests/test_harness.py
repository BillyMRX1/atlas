"""Harness integration tests. All harness CLIs are FAKES living in the disposable
HOME; PATH is restricted so the real claude/codex/agy/pi/opencode are never run."""
import ast
import dataclasses
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from atlas_core import changes, config, harness
from atlas_core.changes import Op
from conftest import write_skill

ALL = ["claude", "codex", "antigravity", "pi", "opencode"]
SECRET = "ATLAS_DUMMY_SECRET_x9"

FAKE_CLAUDE = r'''#!{py}
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
if a == ["--version"]:
    print("9.9.9 (Fake Claude)"); sys.exit(0)
home = Path(os.environ["HOME"])
with open(home / ".fake-calls.log", "a") as fh:
    fh.write("claude " + " ".join(a) + "\n")
f = home / ".claude.json"
data = json.loads(f.read_text()) if f.exists() and f.read_text().strip() else {}
servers = data.setdefault("mcpServers", {})
if a[:4] == ["mcp", "add-json", "-s", "user"] and len(a) == 6:
    if a[4] in servers:
        print("MCP server already exists", file=sys.stderr); sys.exit(1)
    servers[a[4]] = {**json.loads(a[5]), "env": {}}
elif a[:4] == ["mcp", "remove", "-s", "user"] and len(a) == 5:
    if a[4] not in servers:
        print("not found", file=sys.stderr); sys.exit(1)
    del servers[a[4]]
else:
    print("unsupported in fake", file=sys.stderr); sys.exit(2)
f.write_text(json.dumps(data, indent=2))
'''

FAKE_CODEX = r'''#!{py}
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
if a == ["--version"]:
    print("codex-cli 0.0.0-fake"); sys.exit(0)
home = Path(os.environ["HOME"])
with open(home / ".fake-calls.log", "a") as fh:
    fh.write("codex " + " ".join(a) + "\n")
f = home / ".codex" / "config.toml"
text = f.read_text() if f.exists() else ""
if a[:2] == ["mcp", "add"] and len(a) >= 5 and a[3] == "--":
    name, cmd, args = a[2], a[4], a[5:]
    if f"[mcp_servers.{name}]" in text:
        print("exists", file=sys.stderr); sys.exit(1)
    if text and not text.endswith("\n"):
        text += "\n"
    text += f"\n[mcp_servers.{name}]\ncommand = {json.dumps(cmd)}\nargs = {json.dumps(args)}\n"
elif a[:2] == ["mcp", "remove"] and len(a) == 3:
    name, out, skip = a[2], [], False
    for line in text.splitlines(keepends=True):
        if line.startswith("["):
            h = line.strip()
            skip = h == f"[mcp_servers.{name}]" or h.startswith(f"[mcp_servers.{name}.")
        if not skip:
            out.append(line)
    text = "".join(out)
else:
    print("unsupported in fake", file=sys.stderr); sys.exit(2)
f.parent.mkdir(parents=True, exist_ok=True)
f.write_text(text)
'''

FAKE_VERSION_ONLY = r'''#!{py}
import sys
if sys.argv[1:] == ["--version"]:
    print("{name} 0.0.0-fake"); sys.exit(0)
sys.exit(3)
'''

CLAUDE_JSON = {"numStartups": 42, "theme": "dark",
               "mcpServers": {"github": {"type": "stdio", "command": "/opt/bin/github-mcp", "args": ["--ro"],
                                         "env": {"GITHUB_TOKEN": SECRET}}},
               "projects": {"/work/x": {"mcpServers": {}, "allowedTools": []}}}
CODEX_TOML = ('model = "gpt-test"\nmodel_reasoning_effort = "high"\n\n[mcp_servers.node_repl]\ncommand = "node"\n'
              f'args = ["repl.js"]\nenv = {{ NODE_TOKEN = "{SECRET}" }}\n')
PI_MCP = {"autoEnableCodemode": False,
          "mcpServers": {"fs": {"command": "npx", "args": ["-y", "server-fs", "."], "env": {"FS_KEY": SECRET}}}}
OPENCODE = {"$schema": "https://opencode.ai/config.json", "theme": "system",
            "mcp": {"other": {"type": "local", "command": ["other-mcp", "--x"], "enabled": True,
                              "environment": {"OTHER_TOKEN": SECRET}}}}


def _exe(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(0o755)


@pytest.fixture
def env(atlas_env, monkeypatch):
    p = atlas_env
    home = p.home
    fake = home / ".local" / "bin"
    _exe(fake / "claude", FAKE_CLAUDE.replace("{py}", sys.executable))
    _exe(fake / "codex", FAKE_CODEX.replace("{py}", sys.executable))
    for n in ("agy", "pi", "opencode"):
        _exe(fake / n, FAKE_VERSION_ONLY.replace("{py}", sys.executable).replace("{name}", n))
    monkeypatch.setenv("PATH", f"{fake}:/usr/bin:/bin")  # real harness CLIs unreachable
    # Atlas content
    # these tests edit shipped files, so they get a private copy of them
    src = p.root.parent / "source"
    for d in ("schemas", "defaults", "templates", "integrations", "sandbox", "providers", "skills/atlas", "starter"):
        shutil.copytree(p.source / d, src / d)
    p = dataclasses.replace(p, source=src)
    (p.atlas_skill / "SKILL.md").write_text("---\nname: atlas\ndescription: Atlas integration.\n---\n\n# Atlas\n")
    write_skill(p.global_skills, "review-helper")
    # realistic unmanaged harness state
    (home / ".claude.json").write_text(json.dumps(CLAUDE_JSON, indent=2))
    write_skill(home / ".claude" / "skills", "my-own")
    write_skill(home / ".claude" / "skills" / "synced", "sync-a")
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(CODEX_TOML)
    (home / ".codex" / "AGENTS.md").write_text("# My rules\n\nBe concise.\n")
    write_skill(home / ".agents" / "skills", "existing-skill")
    write_skill(home / ".agents" / "skills" / "synced", "sync-b")
    (home / ".agents" / ".skill-lock.json").write_text('{"locked": ["sync-b", "ghost"]}\n')
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".gemini" / "config" / "mcp_config.json").write_bytes(b"")  # the tool may leave a 0-byte file
    write_skill(home / ".gemini" / "config" / "skills", "other-skill")
    (home / ".gemini" / "GEMINI.md").write_text("Gemini notes kept by the owner.")  # no trailing newline
    (home / ".pi" / "agent").mkdir(parents=True)
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(PI_MCP, indent=4) + "\n")
    (home / ".config" / "opencode").mkdir(parents=True)
    oc = home / ".config" / "opencode" / "opencode.json"
    oc.write_text(json.dumps(OPENCODE, indent=2) + "\n")
    oc.chmod(0o640)
    return p


def _apply(p, plan):
    assert plan["id"], plan
    return changes.apply(p, plan["id"], channel="cli-tty", reviewed_id=plan["id"])


def _snapshot(home: Path) -> dict:
    out = {}
    for f in sorted(home.rglob("*")):
        if ".fake-calls.log" in f.name or f.is_relative_to(home / ".local"):
            continue
        if f.is_symlink():
            out[str(f)] = "L:" + os.readlink(f)
        elif f.is_file():
            out[str(f)] = f.read_bytes()
    return out


# ------------------------------------------------------------------ adapters

def test_adapters_validate_against_schema(env):
    good, bad = harness._adapters(env)
    assert not bad
    assert set(good) == {"claude", "codex", "antigravity", "pi", "opencode", "generic-shell"}
    assert good["claude"]["caller_env"] == ["CLAUDECODE"]
    assert harness._is_candidate(good["opencode"]) and not harness._is_candidate(good["claude"])
    for a in good.values():
        assert a.get("reload")


def test_detect_uses_fake_binaries_and_version_only(env):
    d = harness.detect(env, "claude")
    assert d["detected"] and d["binary"].startswith(str(env.home))
    assert d["version"] == "9.9.9 (Fake Claude)"
    assert d["config_paths"]["~/.claude.json"] is True
    assert not (env.home / ".fake-calls.log").exists()  # --version only, no mutating subcommand
    s = harness.summary(env)
    assert s["claude"]["detected"] and s["claude"]["configured"] is False


# ------------------------------------------------------------------- install

def test_install_all_preserves_unmanaged_state(env):
    home = env.home
    lock_before = (home / ".agents" / ".skill-lock.json").read_bytes()
    plan = harness.plan_install(env, ALL)
    for h in ALL:
        assert f"modify {h} configuration" in plan["approval_reasons"]
    assert plan["requires_owner_approval"] and not plan["conflicts"]
    shared = [f for f in plan["files"] if f["path"] == str(home / ".agents" / "skills" / "atlas")]
    assert len(shared) == 1
    _apply(env, plan)

    # skills: links added, unmanaged + other installer's entries untouched
    for d in (home / ".claude" / "skills", home / ".agents" / "skills"):
        assert os.readlink(d / "atlas") == str(env.atlas_skill)
        assert os.readlink(d / "review-helper") == str(env.global_skills / "review-helper")
    assert (home / ".claude" / "skills" / "my-own" / "SKILL.md").is_file()
    assert (home / ".agents" / "skills" / "existing-skill" / "SKILL.md").is_file()
    assert (home / ".agents" / "skills" / "synced" / "sync-b" / "SKILL.md").is_file()
    assert (home / ".agents" / ".skill-lock.json").read_bytes() == lock_before
    assert not (home / ".gemini" / "config" / "skills" / "atlas").exists()  # one placement only

    mcp_cmd = str(env.launch_root / "bin" / "atlas-mcp")
    cj = json.loads((home / ".claude.json").read_text())
    assert cj["numStartups"] == 42 and cj["projects"] == CLAUDE_JSON["projects"]
    assert cj["mcpServers"]["github"] == CLAUDE_JSON["mcpServers"]["github"]
    assert cj["mcpServers"]["atlas"]["command"] == mcp_cmd
    assert cj["mcpServers"]["atlas"]["args"] == ["--caller", "claude", "--home", str(env.root)]

    ct = tomllib.loads((home / ".codex" / "config.toml").read_text())
    assert ct["model"] == "gpt-test" and ct["mcp_servers"]["node_repl"]["command"] == "node"
    assert ct["mcp_servers"]["atlas"] == {"command": mcp_cmd, "args": ["--caller", "codex", "--home", str(env.root)]}

    ag = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text())
    assert ag == {"mcpServers": {"atlas": {"command": mcp_cmd, "args": ["--caller", "antigravity", "--home", str(env.root)]}}}

    pj = json.loads((home / ".pi" / "agent" / "mcp.json").read_text())
    assert pj["autoEnableCodemode"] is False and pj["mcpServers"]["fs"] == PI_MCP["mcpServers"]["fs"]
    assert pj["mcpServers"]["atlas"] == {"command": mcp_cmd, "args": ["--caller", "pi", "--home", str(env.root)]}
    assert (home / ".pi" / "agent" / "mcp.json").read_text().startswith('{\n    "')  # indent kept

    oc_path = home / ".config" / "opencode" / "opencode.json"
    oc = json.loads(oc_path.read_text())
    assert oc["theme"] == "system" and oc["mcp"]["other"] == OPENCODE["mcp"]["other"]
    assert oc["mcp"]["atlas"] == {"type": "local", "command": [mcp_cmd, "--caller", "opencode", "--home", str(env.root)], "enabled": True}
    assert stat.S_IMODE(oc_path.stat().st_mode) == 0o640

    agents_md = (home / ".codex" / "AGENTS.md").read_text()
    assert agents_md.startswith("# My rules\n\nBe concise.\n\n" + harness.BEGIN)
    assert agents_md.rstrip().endswith(harness.END) and "--caller codex" in agents_md
    gem = (home / ".gemini" / "GEMINI.md").read_text()
    assert gem.startswith("Gemini notes kept by the owner.\n\n" + harness.BEGIN)
    cl = (home / ".claude" / "CLAUDE.md").read_text()
    assert cl.startswith(harness.BEGIN) and cl.endswith(harness.END + "\n")

    own = json.loads(env.ownership.read_text())["entries"]
    shared_rec = [r for r in own.values() if r["path"] == str(home / ".agents" / "skills" / "atlas")]
    assert len(shared_rec) == 1 and shared_rec[0]["harnesses"] == ["antigravity", "codex", "opencode", "pi"]
    assert shared_rec[0]["expected_digest"] == "symlink:" + str(env.atlas_skill)
    blk = [r for r in own.values() if r["kind"] == "block" and r["path"].endswith("AGENTS.md")
           and "codex" in r["harnesses"]][0]
    assert blk["file_digest"] == harness.sha256_bytes((home / ".codex" / "AGENTS.md").read_bytes())
    assert blk["created_file"] is False

    docs = {d["id"]: d for d in harness.doctor(env)}
    for h in ALL:
        d = docs[h]
        assert d["detected"] and d["configured"] and d["verified"] is False
        assert {c: v["status"] for c, v in d["components"].items()} == \
            {"skills": "installed", "mcp": "installed", "instructions": "installed"}, (h, d["issues"])
        assert d["reload_required"]
    assert docs["generic-shell"]["components"]["mcp"]["status"] == "unsupported"


def test_second_install_is_a_noop(env):
    _apply(env, harness.plan_install(env, ALL))
    again = harness.plan_install(env, ALL)
    assert again["id"] is None and again["status"] == "noop" and again["files"] == []
    assert all(i["action"] == "none" for h in again["harnesses"] for i in h["items"])


def test_zero_byte_mcp_config_roundtrip(env):
    f = env.home / ".gemini" / "config" / "mcp_config.json"
    _apply(env, harness.plan_install(env, ["antigravity"], ["mcp"]))
    assert json.loads(f.read_text())["mcpServers"]["atlas"]["args"] == ["--caller", "antigravity", "--home", str(env.root)]
    _apply(env, harness.plan_uninstall(env, ["antigravity"]))
    assert f.read_bytes() == b""


def test_shared_skills_dir_once_and_kept_while_shared(env):
    plan = harness.plan_install(env, ["codex", "pi"], ["skills"])
    link = str(env.home / ".agents" / "skills" / "atlas")
    assert [f["path"] for f in plan["files"]].count(link) == 1
    items = {h["harness"]: h["items"] for h in plan["harnesses"]}
    assert any(i["path"] == link and i["shared_with"] == ["pi"] for i in items["codex"])
    _apply(env, plan)
    # uninstall codex only: link stays (still used by pi), ownership updated
    un = harness.plan_uninstall(env, ["codex"])
    assert link not in [f["path"] for f in un["files"] if f["op"] == "delete"]
    _apply(env, un)
    assert os.readlink(link) == str(env.atlas_skill)
    _apply(env, harness.plan_uninstall(env, ["pi"]))
    assert not os.path.lexists(link)


# --------------------------------------------------------- drift / conflict

def test_drift_detected_and_not_overwritten(env):
    _apply(env, harness.plan_install(env, ["antigravity", "pi"]))
    gem = env.home / ".gemini" / "GEMINI.md"
    gem.write_text(gem.read_text().replace("Atlas is this user's", "Atlas is SOMEONE's"))
    pm = env.home / ".pi" / "agent" / "mcp.json"
    data = json.loads(pm.read_text())
    data["mcpServers"]["atlas"]["args"] = ["--caller", "tampered"]
    pm.write_text(json.dumps(data, indent=4) + "\n")
    gem_b, pm_b = gem.read_bytes(), pm.read_bytes()

    docs = {d["id"]: d for d in harness.doctor(env)}
    assert docs["antigravity"]["components"]["instructions"]["status"] == "drift"
    assert docs["pi"]["components"]["mcp"]["status"] == "drift"
    assert any(i.get("status") == "drift" and i["fix"] for i in docs["pi"]["issues"])

    plan = harness.plan_install(env, ["antigravity", "pi"])
    assert plan["id"] is None  # nothing else to do; drifted entries are not rewritten
    reported = {(c["path"], c["status"]) for c in plan["conflicts"]}
    assert (str(gem), "drift") in reported and (str(pm), "drift") in reported
    assert gem.read_bytes() == gem_b and pm.read_bytes() == pm_b


def test_removed_owned_entry_is_reinstalled(env):
    _apply(env, harness.plan_install(env, ["pi"], ["skills"]))
    link = env.home / ".agents" / "skills" / "atlas"
    link.unlink()
    d = {x["id"]: x for x in harness.doctor(env)}["pi"]
    assert d["components"]["skills"]["status"] == "drift"
    _apply(env, harness.plan_install(env, ["pi"], ["skills"]))
    assert os.readlink(link) == str(env.atlas_skill)


def test_unmanaged_atlas_entries_are_conflicts_and_untouched(env):
    home = env.home
    cj = dict(CLAUDE_JSON, mcpServers={**CLAUDE_JSON["mcpServers"], "atlas": {"command": "/usr/local/bin/other"}})
    (home / ".claude.json").write_text(json.dumps(cj, indent=2))
    (home / ".gemini" / "config" / "mcp_config.json").write_text('{"mcpServers": {"atlas": {"command": "mine"}}}')
    write_skill(home / ".agents" / "skills", "atlas", "Someone else's atlas skill")
    (home / ".claude" / "CLAUDE.md").parent.mkdir(parents=True, exist_ok=True)
    before = _snapshot(home)

    plan = harness.plan_install(env, ["claude", "antigravity"])
    conf = {(c["path"], c["key"]) for c in plan["conflicts"]}
    assert (str(home / ".claude.json"), "mcpServers.atlas") in conf
    assert (str(home / ".gemini" / "config" / "mcp_config.json"), "mcpServers.atlas") in conf
    assert (str(home / ".agents" / "skills" / "atlas"), "atlas") in conf
    assert all(c["status"] == "conflict" and c["fix"] for c in plan["conflicts"])
    _apply(env, plan)  # the rest still installs
    after = _snapshot(home)
    for k in (str(home / ".claude.json"), str(home / ".gemini" / "config" / "mcp_config.json"),
              str(home / ".agents" / "skills" / "atlas" / "SKILL.md")):
        assert after[k] == before[k]
    assert not (home / ".fake-calls.log").exists()  # no CLI call for the conflicting entry
    docs = {d["id"]: d for d in harness.doctor(env)}
    assert docs["claude"]["components"]["mcp"]["status"] == "conflict"
    assert docs["antigravity"]["components"]["skills"]["status"] == "conflict"
    assert docs["claude"]["components"]["skills"]["status"] == "installed"


def test_protected_path_refused(env):
    pol = env.config / "policy.yaml"
    pol.write_text(pol.read_text() + "  - ~/.pi/agent/AGENTS.md\n")
    plan = harness.plan_install(env, ["pi"])
    target = str(env.home / ".pi" / "agent" / "AGENTS.md")
    assert any(c["path"] == target and c["reason"] == "protected path" for c in plan["conflicts"])
    assert target not in [f["path"] for f in plan["files"]]
    lock = env.home / ".agents" / ".skill-lock.json"
    with pytest.raises(changes.Forbidden):
        changes.stage(env, "harness.install", "evil", [Op("write", str(lock), base=None, data=b"{}")],
                      extra_roots=[lock])
    assert config.is_protected(env, env.home / ".agents" / "skills" / "synced" / "sync-b")


def test_apply_over_mcp_channel_requires_owner(env):
    before = _snapshot(env.home)
    plan = harness.plan_install(env, ["pi"])
    with pytest.raises(changes.ApprovalRequired):
        changes.apply(env, plan["id"], channel="mcp")
    with pytest.raises(changes.ApprovalRequired):
        changes.apply(env, plan["id"], channel="cli")
    assert _snapshot(env.home) == before and not env.ownership.exists()


def test_exec_guard_refuses_real_binary_outside_fake_home(env, monkeypatch, tmp_path):
    outside = tmp_path / "outside-bin"
    _exe(outside / "claude", "#!/bin/sh\nexit 99\n")
    monkeypatch.setenv("PATH", f"{outside}:/usr/bin:/bin")
    with pytest.raises(changes.Forbidden):
        harness.plan_install(env, ["claude"], ["mcp"])


def test_exec_ops_pin_home_and_absolute_fake_binary(env):
    plan = harness.plan_install(env, ["claude", "codex"], ["mcp"])
    stored = changes.load(env, plan["id"])
    execs = [o for o in stored["ops"] if o["op"] == "exec"]
    assert len(execs) == 2
    for o in execs:
        assert o["argv"][:2] == ["/usr/bin/env", f"HOME={env.home}"]
        assert o["argv"][2].startswith(str(env.home / ".local" / "bin"))
        assert o["affects"] == [o["path"]]
    codex = [o for o in execs if o["argv"][2].endswith("codex")][0]
    assert codex["argv"][3:] == ["mcp", "add", "atlas", "--", str(env.launch_root / "bin" / "atlas-mcp"), "--caller", "codex", "--home", str(env.root)]


# ------------------------------------------------------------- uninstall

def test_uninstall_removes_only_atlas_entries(env):
    home = env.home
    _apply(env, harness.plan_install(env, ALL))
    # owner edits after install: text outside the fence, a new MCP server, and a drifted Atlas entry
    cl = home / ".claude" / "CLAUDE.md"
    cl.write_text(cl.read_text() + "\nMy own note after Atlas.\n")
    pm = home / ".pi" / "agent" / "mcp.json"
    d = json.loads(pm.read_text())
    d["mcpServers"]["new-one"] = {"command": "new-mcp"}
    pm.write_text(json.dumps(d, indent=4) + "\n")
    ag = home / ".gemini" / "config" / "mcp_config.json"
    a = json.loads(ag.read_text())
    a["mcpServers"]["atlas"]["args"].append("--edited")
    ag.write_text(json.dumps(a))
    ag_b = ag.read_bytes()

    plan = harness.plan_uninstall(env)
    assert "remove Atlas entries from harness configuration" in plan["approval_reasons"]
    assert [(c["path"], c["status"]) for c in plan["conflicts"]] == [(str(ag), "drift")]
    _apply(env, plan)

    assert cl.read_text() == "\nMy own note after Atlas.\n"  # kept: owner content outside the fence
    assert not (home / ".config" / "opencode" / "AGENTS.md").exists()  # Atlas created it, now empty → deleted
    assert (home / ".codex" / "AGENTS.md").read_text() == "# My rules\n\nBe concise.\n"
    assert (home / ".gemini" / "GEMINI.md").read_text() == "Gemini notes kept by the owner.\n"
    pj = json.loads(pm.read_text())
    assert set(pj["mcpServers"]) == {"fs", "new-one"} and pj["autoEnableCodemode"] is False
    assert ag.read_bytes() == ag_b  # drifted entry left alone
    cj = json.loads((home / ".claude.json").read_text())
    assert "atlas" not in cj["mcpServers"] and cj["mcpServers"]["github"] == CLAUDE_JSON["mcpServers"]["github"]
    ct = tomllib.loads((home / ".codex" / "config.toml").read_text())
    assert "atlas" not in ct["mcp_servers"] and "node_repl" in ct["mcp_servers"]
    oc = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
    assert oc == OPENCODE
    for dd in (home / ".claude" / "skills", home / ".agents" / "skills"):
        assert not os.path.lexists(dd / "atlas") and not os.path.lexists(dd / "review-helper")
    assert (home / ".claude" / "skills" / "my-own").is_dir()
    own = json.loads(env.ownership.read_text())["entries"]
    assert [r["path"] for r in own.values()] == [str(ag)]  # only the conflicting record remains
    docs = {x["id"]: x for x in harness.doctor(env)}
    assert docs["antigravity"]["components"]["mcp"]["status"] == "drift"
    assert docs["claude"]["configured"] is False


# -------------------------------------------------------------- rollback

def test_rollback_restores_pre_install_bytes(env):
    before = _snapshot(env.home)
    res = _apply(env, harness.plan_install(env, ALL))
    rb = changes.plan_restore(env, res["backup"])
    assert not rb["meta"]["conflicts"]
    _apply(env, rb)
    assert _snapshot(env.home) == before
    assert not env.ownership.exists()


def test_native_install_rejects_changed_config_after_review(env):
    cfg = env.home / ".codex" / "config.toml"
    plan = harness.plan_install(env, ["codex"], ["mcp"])
    cfg.write_text(cfg.read_text() + "\n# saved externally after review\n")
    assert str(cfg) in changes.preview(env, plan["id"])["stale_paths"]
    with pytest.raises(changes.StaleChange):
        _apply(env, plan)
    assert not env.ownership.exists()
    assert cfg.read_text().endswith("# saved externally after review\n")


def test_interrupted_sync_recovers_then_can_retry_and_rollback(env):
    _apply(env, harness.plan_install(env, ["pi", "antigravity"]))
    before = _snapshot(env.home)
    ownership = env.ownership.read_bytes()
    write_skill(env.global_skills, "sync-after-interruption")
    bootstrap = env.adapters.parent / "bootstrap.md"
    bootstrap.write_text(bootstrap.read_text() + "\nFixture revision.\n")
    plan = harness.plan_sync(env)
    crash = """
import os
import sys
from atlas_core import changes
from atlas_core.paths import AtlasPaths

replace = changes._replace_target
def interrupt_after_first_write(target, new, saved):
    replace(target, new, saved)
    os._exit(73)

changes._replace_target = interrupt_after_first_write
changes.apply(AtlasPaths.from_env(), sys.argv[1], channel="cli-tty", reviewed_id=sys.argv[1])
"""
    proc = subprocess.run([sys.executable, "-c", crash, plan["id"]], timeout=15)
    assert proc.returncode == 73
    assert _snapshot(env.home) != before
    with pytest.raises(changes.RecoveryRequired, match="before applying another"):
        _apply(env, plan)
    assert changes.recover(env)["status"] == "rolled_back"
    assert _snapshot(env.home) == before
    assert env.ownership.read_bytes() == ownership
    assert changes.recover(env)["status"] == "nothing_to_recover"
    result = _apply(env, harness.plan_sync(env))
    assert _snapshot(env.home) != before
    _apply(env, changes.plan_restore(env, result["backup"]))
    assert _snapshot(env.home) == before


def test_rollback_reports_conflict_when_changed_since(env):
    res = _apply(env, harness.plan_install(env, ["antigravity", "pi"]))
    gem = env.home / ".gemini" / "GEMINI.md"
    gem.write_text(gem.read_text() + "\nedited after install\n")
    rb = changes.plan_restore(env, res["backup"])
    assert str(gem) in rb["meta"]["conflicts"]
    before = _snapshot(env.home)
    ownership = env.ownership.read_bytes()
    assert rb["status"] == "conflict" and rb["id"] is None
    assert _snapshot(env.home) == before
    assert env.ownership.read_bytes() == ownership


# ------------------------------------------------------------ sync / misc

def test_sync_links_new_skill_and_removes_disabled(env):
    _apply(env, harness.plan_install(env, ["codex"], ["skills"]))
    write_skill(env.global_skills, "new-skill")
    plan = harness.plan_sync(env)
    assert [f["path"] for f in plan["files"] if f["op"] == "symlink"] == \
        [str(env.home / ".agents" / "skills" / "new-skill")]
    _apply(env, plan)
    (env.config / "skills.yaml").write_text("disabled: [review-helper]\n")
    plan = harness.plan_sync(env)
    assert [f["path"] for f in plan["files"] if f["op"] == "delete"] == \
        [str(env.home / ".agents" / "skills" / "review-helper")]
    _apply(env, plan)
    assert not os.path.lexists(env.home / ".agents" / "skills" / "review-helper")
    assert harness.plan_sync(env)["status"] == "noop"


def test_verification_is_read_not_claimed(env):
    _apply(env, harness.plan_install(env, ["pi"]))
    d = {x["id"]: x for x in harness.doctor(env)}["pi"]
    assert d["verified"] is False and d["reload_required"]
    (env.state / "verification.json").write_text(json.dumps({"pi": {"verified_at": "2999-01-01T00:00:00+00:00",
                                                                     "method": "real-harness"}}))
    d = {x["id"]: x for x in harness.doctor(env)}["pi"]
    assert d["verified"] is True and d["reload_required"] is None
    assert d["verification"]["method"] == "real-harness"


def test_import_inventory_never_returns_secrets(env):
    inv = {h: harness.import_inventory(env, h) for h in ALL}
    blob = json.dumps(inv)
    assert SECRET not in blob and "--ro" not in blob and "repl.js" not in blob
    gh = [s for s in inv["claude"]["mcp_servers"] if s["name"] == "github"][0]
    assert gh == {"name": "github", "transport": "stdio", "command": "github-mcp", "env_keys": ["GITHUB_TOKEN"],
                  "enabled": True, "managed_by_atlas": False}
    assert [s["env_keys"] for s in inv["codex"]["mcp_servers"]] == [["NODE_TOKEN"]]
    assert inv["opencode"]["mcp_servers"][0]["env_keys"] == ["OTHER_TOKEN"]
    assert inv["antigravity"]["mcp_servers"] == []  # 0-byte file
    names = {(s["name"], s["group"]) for s in inv["antigravity"]["skills"]}
    assert {("existing-skill", None), ("sync-b", "synced"), ("other-skill", None)} <= names
    assert any(s["name"] == "sync-b" and s["protected"] for s in inv["pi"]["skills"])
    assert {s["name"] for s in inv["claude"]["skills"]} == {"my-own", "sync-a"}
    with pytest.raises(harness.HarnessError):
        harness.import_inventory(env, "nope")


# ---- the registered home (a harness starts without the terminal's environment)

HOMES = ["personal", "wörk space", "company"]


def _registered(home: Path) -> dict[str, list[str]]:
    js = lambda f, k: json.loads((home / f).read_text())[k]["atlas"]      # noqa: E731
    out = {h: [e["command"], *e["args"]] for h, e in {
        "claude": js(".claude.json", "mcpServers"), "antigravity": js(".gemini/config/mcp_config.json", "mcpServers"), "pi": js(".pi/agent/mcp.json", "mcpServers"),
        "codex": tomllib.loads((home / ".codex" / "config.toml").read_text())["mcp_servers"]["atlas"]}.items()}
    return {**out, "opencode": js(".config/opencode/opencode.json", "mcp")["command"]}


@pytest.mark.parametrize("name", HOMES)
def test_every_registration_and_fallback_names_its_home(env, name):
    root = env.root.parent / name
    shutil.copytree(env.root, root)
    mine = dataclasses.replace(env, root=root)
    plan = harness.plan_install(mine, ALL)
    changes.apply(mine, plan["id"], channel="cli-tty")
    for argv in _registered(env.home).values():
        assert argv[argv.index("--home") + 1] == str(root)
    block = (env.home / ".codex" / "AGENTS.md").read_text()
    argv = shlex.split(re.search(r"fallback: `(.*?) <command>`", block)[1])
    assert argv[argv.index("--home") + 1] == str(root)
    assert harness.plan_sync(mine)["status"] == "noop"
    other = harness.plan_install(env, ALL)          # a second home does not take over the first one's entries
    assert {c["component"] for c in other["conflicts"]} >= {"mcp", "instructions"} and "--home" in _registered(env.home)["pi"]


def test_an_older_registration_without_a_home_is_updated_by_sync(env, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(harness, "_mcp_args", lambda _p, hid: ["--caller", hid])
        plan = harness.plan_install(env, ALL)
        changes.apply(env, plan["id"], channel="cli-tty")
    assert "--home" not in _registered(env.home)["claude"]
    said = [i for h in harness.doctor(env) for i in h.get("issues", []) if "out of date" in i["message"]]
    assert said and all(f"--home {shlex.quote(str(env.root))} sync" in i["fix"] for i in said)
    plan = harness.plan_sync(env)
    changes.apply(env, plan["id"], channel="cli-tty")
    assert all(argv[-2:] == ["--home", str(env.root)] for argv in _registered(env.home).values())


@pytest.mark.parametrize("program", ["cli", "gateway"])
def test_the_home_argument_wins_and_is_never_guessed(tmp_path, program):
    core = Path(harness.__file__).resolve().parents[1]
    user = tmp_path / "user"
    user.mkdir()

    def run(*args, **env_):
        return subprocess.run([sys.executable, "-P", "-m", f"atlas_core.{program if args[0] != 'init!' else 'cli'}", *[a for a in args if a != "init!"]],
                              env={"PATH": "/usr/bin:/bin", "HOME": str(user), "PYTHONPATH": str(core), **env_}, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    named = tmp_path / HOMES[1]
    (tmp_path / "two\nlines").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "two\nlines")
    assert run("init!", "init").returncode == 0 and run("init!", "--home", str(named), "init").returncode == 0
    if program == "cli":
        r = run("--home", str(named), "--json", "status", ATLAS_HOME=str(user / ".atlas"))
        assert json.loads(r.stdout)["atlas_root"] == str(named)
    for bad, why in (("relative/home", "absolute"), ("", "absolute"), ("~no-such-user/x", "--home"), (str(tmp_path / "a`b"), "backtick"),
                     (str(tmp_path / "a\nb"), "control character"), (str(tmp_path / "<!-- atlas:end -->"), "<!--"), (str(tmp_path / "link"), "control character"), (str(tmp_path / "missing"), "no Atlas home")):
        r = run(f"--home={bad}", *(["status"] if program == "cli" else []), ATLAS_HOME=str(named))
        assert r.returncode == 2 and why in r.stderr and not (tmp_path / "missing").exists(), r.stderr


def test_commands_shown_to_the_owner_name_a_custom_home(env):
    from atlas_core.paths import AtlasPaths
    assert AtlasPaths(root=env.home / ".atlas", home=env.home).command("changes apply x") == "atlas changes apply x"
    assert AtlasPaths(root=env.home / "my home", home=env.home).command("init") == f"atlas --home '{env.home}/my home' init"


def test_a_tool_that_was_never_connected_has_nothing_to_fix(env):
    d = env.root / "skills" / "global" / "my-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: my-skill\ndescription: Use when testing.\n---\n\nText.\n")
    assert not [i for h in harness.doctor(env) for i in h["issues"]]
    plan = harness.plan_install(env, ["pi"], components=["mcp"])
    changes.apply(env, plan["id"], channel="cli-tty")
    said = {h["id"]: [i["message"] for i in h["issues"]] for h in harness.doctor(env)}
    assert any("not linked yet" in m for m in said["pi"]) and not said["claude"]


def test_following_a_printed_command_changes_the_home_it_came_from(tmp_path):
    core = Path(harness.__file__).resolve().parents[1]
    user, named = tmp_path / "user", tmp_path / "work home"
    user.mkdir()

    def run(*args):
        return subprocess.run([sys.executable, "-P", "-m", "atlas_core.cli", *args], env={"PATH": "/usr/bin:/bin", "HOME": str(user), "PYTHONPATH": str(core)},
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    run("init")
    out = run("--home", str(named), "init").stdout + run("--home", str(named), "starter", "list").stdout + run("--home", str(named), "projects", "list").stdout
    for home in ((), ("--home", str(named))):
        r = run(*home, "agents", "create", "my-agent", "--name", "My Agent", "--description", "Does one thing for a test.")
        assert r.returncode == 0, r.stderr
    out += r.stdout
    shown = re.findall(r"atlas (?:--home '[^']+' )?(?:agents|starter|projects|doctor|sync)\b", out)
    assert len(shown) >= 5 and all(f"--home '{named}'" in s for s in shown), shown
    again = run("--home", str(named), "agents", "create", "my-agent", "--name", "My Agent", "--description", "Does one thing for a test.")
    assert f"--home '{named}' agents discard my-agent" in again.stderr
    argv = shlex.split(re.search(r"Next: atlas (.*?)   ", r.stdout)[1])
    assert run(*argv).returncode == 0
    state = lambda *h: json.loads(run(*h, "--json", "agents", "list").stdout)[0]["status"]
    assert state("--home", str(named)) == "active" and state() != "active"


def test_letter_case_of_the_home_does_not_change_the_entries(env, monkeypatch):
    from atlas_core.paths import AtlasPaths
    real = env.root.parent / "Work Home"
    shutil.copytree(env.root, real)
    other = real.parent / "WORK HOME"
    if not other.exists():
        pytest.skip("this disk tells upper and lower case apart")
    monkeypatch.setenv("ATLAS_HOME", str(other))
    assert AtlasPaths.from_env().root == real.resolve()


def test_a_placeholder_in_the_home_path_is_not_filled_in(env):
    odd = dataclasses.replace(env, root=env.root.parent / "{{harness}}")
    assert "{{harness}}'" in harness._render_block(odd, "codex")


def test_no_message_shows_a_command_that_may_reach_another_home():
    """Every command in a message comes from `paths.command` or `hint`, which name the home. Only the texts below may write one out."""
    core = Path(harness.__file__).resolve().parent
    allowed = ("need it", "writes to the tool", "is refused. Loading agents", "with --home, if", "# `atlas agents create", "open the URL printed", "Open the URL printed",
               "for a new one-time URL", "atlas skills import", "run any command while holding", "Enforced for all Atlas-mediated")                        # these name a command, they do not ask for it, or say how to reach the home
    verbs = r"(agents|changes|sync|projects|policy|skills|starter|schedule|scheduler|runtime|install|uninstall|doctor|init|run|result|gui|resources|mcp|models|worker|handoff)"
    found = []
    for f in core.rglob("*.py"):
        tree = ast.parse(f.read_text())
        docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef)) and n.body and isinstance(n.body[0], ast.Expr)}
        found += [f"{f.name}:{n.lineno}: {n.value.strip()[:140]}" for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and id(n) not in docs and re.search(r"(?<![\w/.-])atlas " + verbs + r"\b", n.value) and not any(a in n.value for a in allowed)]
    assert found == []


def test_the_web_page_writes_out_no_command_for_the_home():
    """Pages use `command(...)` from lib.js. Only the sign-in message cannot: the server does not answer there."""
    static = Path(harness.__file__).resolve().parents[2] / "gui" / "static"
    found = [f"{f.name}: {m[0]}" for f in sorted(static.rglob("*.js")) for m in re.finditer(r"\batlas (agents|changes|sync|schedule|run|install|doctor|projects|skills|gui)\b", f.read_text())]
    assert found == ["app.js: atlas gui"]
