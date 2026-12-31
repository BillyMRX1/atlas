"""The source repository and the packages built from it hold no personal installation. Checks Git content, not the developer's folder,
so installing agents or skills locally never breaks it and committing them always does."""
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PERSONAL = re.compile(r"/Users/(?!\(|\[|\.\.)[a-z]|[A-Za-z0-9._%+-]+@(gmail|icloud|outlook|yahoo|hotmail)\.")


def tracked(*where) -> list[str]:
    r = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--", *where], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("not a Git checkout")
    return [f for f in r.stdout.split("\0") if f]


def test_no_agents_or_installed_skills_are_committed():
    assert [f for f in tracked("agents", "skills/global") if not f.endswith(".gitkeep")] == []


def test_no_private_runtime_state_is_committed():
    assert [f for f in tracked("state", "logs", "backups") if not f.endswith(".gitkeep")] == []


def test_no_personal_paths_or_addresses_anywhere():
    hits = [f for f in tracked() if (REPO / f).is_file() and PERSONAL.search((REPO / f).read_text(errors="replace"))]
    assert hits == []


def test_no_symbolic_links_or_unexpected_binaries():
    files = [REPO / f for f in tracked()]
    assert [str(f) for f in files if f.is_symlink()] == []
    assert [str(f) for f in files if f.is_file() and b"\0" in f.read_bytes()] == []


def test_defaults_name_no_model_server_or_time_zone():
    """What ships must not carry one person's setup into another person's installation."""
    texts = {f: (REPO / f).read_text() for f in tracked("defaults", "templates", "starter", "skills", "integrations")}
    assert texts
    for f, t in texts.items():
        zones = set(re.findall(r"^\s*timezone:\s*(\S+)", t, re.M))
        models = set(re.findall(r"^\s*model:\s*(\S+)", t, re.M))
        assert zones <= {"UTC"}, f
        assert all(m == "inherit" or m.startswith("example-") for m in models), (f, models)


def test_no_personal_configuration_is_committed():
    """User configuration lives in the Atlas home. The repository ships defaults that enable nothing."""
    import yaml
    assert tracked("config", "mcp", "tools/registry.yaml") == []
    prov = yaml.safe_load((REPO / "defaults" / "providers.yaml").read_text())["providers"]
    assert not any(p["delegation_authorized"] or p.get("endpoint") or p.get("api_key_ref") or p["models"] for p in prov.values())


def test_tests_never_use_owner_configuration(atlas_env):
    text = "".join(f.read_text() for f in (atlas_env.root / "config").glob("*.yaml"))
    assert yaml_ids(atlas_env) == [] and "endpoint: http://127.0.0.1:9/v1" in text
    assert [p.name for p in (atlas_env.root / "skills" / "global").iterdir()] == []


def yaml_ids(env):
    from atlas_core import config
    return [p["id"] for p in config.projects(env)]


# ---- the same rules, tried on made-up content: a rule that finds nothing must be shown to work

SECRET = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----\n[A-Za-z0-9+/=]{20}|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{60,}"
                    r"|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}|\bxox[abpr]-[0-9]{8,}-[A-Za-z0-9-]{10,}|\b[0-9]{8,10}:AA[A-Za-z0-9_-]{33}\b")
LOCAL_FILE = re.compile(r"(^|/)(\.env(\.(?!example)[^/]+)?|\.DS_Store|\.netrc|id_(rsa|ed25519)|auth\.json|credentials(\.json)?|cookies[^/]*|atlas-home\.json|ownership\.json"
                        r"|[^/]+\.(db|sqlite3?|db-wal|db-shm|pem|p12|key|gguf|safetensors|ndjson|log|bak|orig)([.-][^/]+)?)$")
TOP = {".editorconfig", ".gitattributes", ".github", ".gitignore", "CHANGELOG.md", "CONTRIBUTING.md", "README.md", "ROADMAP.md", "SECURITY.md", "LICENSE", "NOTICE",
       "agents", "bin", "core", "defaults", "docs", "examples", "gui", "integrations", "providers", "pyproject.toml", "sandbox", "schemas", "skills", "starter",
       "templates", "tests", "uv.lock", "install.sh", "install.cmd", "scripts", "manual", "dev", "AGENTS.md", "CLAUDE.md", "AI-INSTALL.md"}


@pytest.mark.parametrize("rule,bad,fine", [
    (PERSONAL, ["/Users/" + "somebody/code", "someone@" + "gmail.com"], ["/Users/(name)", "someone@example.com", "~/code"]),
    (SECRET, ["AKIA" + "A1" * 8, "ghp_" + "a1" * 18, "sk-ant-" + "a1b2" * 10, "123456789:AA" + "b" * 33, "-----BEGIN PRIVATE KEY-----\n" + "A" * 24],
     ["AKIA", "sk-...", "api_key_ref: keychain:my-server", "ghp_short"]),
    (LOCAL_FILE, [".env", "a/.env.local", "x/scheduler.db", "scheduler.db-wal", "m.gguf", "events-2026-01.ndjson", "projects.yaml.bak", "projects.yaml.bak.2026", "state/ownership.json", ".DS_Store"],
     ["schemas/scheduler-store.sql", "docs/environment.md", ".env.example", "core/keyboard.py", "core/backup.py", "catalog.md"])], ids=["personal", "secret", "local-file"])
def test_the_rules_find_what_they_should(rule, bad, fine):
    assert all(rule.search(b) for b in bad) and not any(rule.search(f) for f in fine)


def test_no_credentials_are_committed():
    assert [f for f in tracked() if (REPO / f).is_file() and SECRET.search((REPO / f).read_text(errors="replace"))] == []


def test_no_local_files_or_unknown_folders_are_committed():
    files = tracked()
    assert [f for f in files if LOCAL_FILE.search(f)] == []
    assert {f.split("/")[0] for f in files} <= TOP


def test_the_program_reads_no_folder_of_its_author():
    """Code may name a tool's standard folder, or Atlas's own. A folder like ~/work/... would be somebody's machine."""
    known = re.compile(r"~/(\.[a-z]|Library/|atlas|keys/|<)")
    for f in tracked("core", "defaults", "templates", "starter", "sandbox", "integrations", "schemas", "bin"):
        for m in re.finditer(r"~/[\w.<][^\s\"'`),;\]}]*", (REPO / f).read_text(errors="replace")):
            assert known.match(m[0]) or m[0].startswith(("~/code", "~/path", "~/Projects", "~/projects", "~/...")), (f, m[0])


def test_starter_and_example_content_is_the_known_set():
    """Another agent or skill here is either a decision (change this list) or somebody's own by accident."""
    names = {f.split("/")[2] for f in tracked("starter/agents", "starter/skills")}
    assert names == {"code-reviewer", "documentation-writer", "qa-engineer", "research-assistant", "software-engineer", "reproduce-a-bug", "write-release-notes"}
    assert {f.split("/")[1] for f in tracked("skills")} == {"atlas"}


def test_packages_hold_only_what_is_listed():
    """The wheel takes one package and named folders; the source archive takes named paths. None of them may be a user's folder."""
    import tomllib
    build = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]
    listed = [*build["wheel"]["force-include"], *build["sdist"]["only-include"]]
    assert build["wheel"]["packages"] == ["core/atlas_core"]
    assert not {"agents", "skills", "config", "mcp", "state", "logs", "backups", "schedules", "."} & {p.rstrip("/") for p in listed}
    assert all((REPO / p).exists() for p in listed)
    assert [p for p in {f.split("/")[0] for f in tracked()} - {"agents", "skills", "providers", "pyproject.toml"} if p not in build["sdist"]["only-include"]] == []


def test_optional_integrations_are_not_required(tmp_path):
    """With none of the supported tools, no quota reader and no model server on the machine, Atlas still starts and explains itself."""
    import json
    import os
    import sys
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "ATLAS_HOME": str(tmp_path / "h"), "ATLAS_COORDINATION_DIR": str(tmp_path / "c"),
           "PYTHONPATH": str(REPO / "core"), "TMPDIR": os.environ.get("TMPDIR", "/tmp")}

    def atlas(*a):
        return subprocess.run([sys.executable, "-P", "-m", "atlas_core.cli", *a], env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert atlas("init").returncode == 0
    r = atlas("--json", "doctor", "--system")
    assert r.returncode == 0 and not [c for c in json.loads(r.stdout) if c["state"] == "problem"], r.stdout + r.stderr
    for cmd in (["agents", "list"], ["starter", "list"], ["models"], ["scheduler", "status"], ["doctor"]):
        assert atlas(*cmd).returncode == 0, cmd
