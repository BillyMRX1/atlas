"""The source repository holds no personal installation. Checks Git content, not the developer's folder,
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
