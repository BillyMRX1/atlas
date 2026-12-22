"""Project handoff bundle: authorization, optimistic concurrency, secret rejection, git facts."""
import json
import os
import subprocess

import pytest
import yaml


def api():
    from atlas_core import api as a
    return a


@pytest.fixture
def projs(atlas_env, tmp_path):
    dirs = {k: tmp_path / k for k in ("w", "ro", "nev", "other")}
    for d in dirs.values():
        d.mkdir()
    f = atlas_env.config / "projects.yaml"
    d = yaml.safe_load(f.read_text())
    d["projects"] = [{"id": "w", "path": str(dirs["w"]), "access": "write"},
                     {"id": "ro", "path": str(dirs["ro"]), "access": "read_only"},
                     {"id": "nev", "path": str(dirs["nev"]), "access": "never"}]
    f.write_text(yaml.safe_dump(d))
    return dirs


def test_read_empty_then_update_and_conflict(atlas_env, projs):
    r = api().handoff_read(str(projs["w"]))
    assert r["version"] == 0 and not r["exists"] and r["sections"]["Objective"] == ""
    assert "Unresolved issues and approval gates" in r["section_names"]
    u = api().handoff_update(str(projs["w"]), 0, {"Objective": "Ship the runner", "Decisions": "No fallback."},
                             by="codex")
    assert u["version"] == 1
    sub = projs["w"] / "sub"
    sub.mkdir()
    r = api().handoff_read(str(sub))                     # subdir resolves to the project root bundle
    assert r["version"] == 1 and r["sections"]["Objective"] == "Ship the runner" and r["updated_by"] == "codex"
    with pytest.raises(Exception) as ei:
        api().handoff_update(str(projs["w"]), 0, {"Completed": "stale write"})
    assert ei.value.code == "conflict" and ei.value.details["current_version"] == 1
    u = api().handoff_update(str(projs["w"]), 1, {"completed": "resolver"})
    assert u["version"] == 2
    r = api().handoff_read(str(projs["w"]))
    assert r["sections"]["Completed"] == "resolver" and r["sections"]["Decisions"] == "No fallback."
    st = json.loads((projs["w"] / ".ai" / "state.json").read_text())
    assert st["version"] == 2 and {"branch", "commit", "dirty"} <= set(st["git"])
    md = (projs["w"] / ".ai" / "handoff.md").read_text()
    assert "## In progress / next action" in md and "## Relevant files" in md


def test_secret_and_invalid_sections_rejected(atlas_env, projs):
    for text in ("token: ATLAS_DUMMY_SECRET_abc123", "api_key = sk-ant-abcdefghijklmnopqrstuvwxyz"):
        with pytest.raises(Exception) as ei:
            api().handoff_update(str(projs["w"]), 0, {"Decisions": text})
        assert ei.value.code == "secret_detected"
    assert not (projs["w"] / ".ai" / "handoff.md").exists()
    with pytest.raises(Exception) as ei:
        api().handoff_update(str(projs["w"]), 0, {"Transcript": "x"})
    assert ei.value.code == "invalid"
    logs = "".join(f.read_text() for f in atlas_env.logs.glob("*.ndjson"))
    assert "ATLAS_DUMMY_SECRET" not in logs


def test_authorization(atlas_env, projs):
    assert api().handoff_read(str(projs["ro"]))["access"] == "read_only"
    with pytest.raises(Exception) as ei:
        api().handoff_update(str(projs["ro"]), 0, {"Objective": "x"})
    assert ei.value.code == "workspace_unauthorized"
    for d in (projs["nev"], projs["other"]):
        with pytest.raises(Exception) as ei:
            api().handoff_read(str(d))
        assert ei.value.code == "workspace_unauthorized"


def test_symlinked_bundle_refused(atlas_env, projs, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.symlink(target, projs["w"] / ".ai")
    with pytest.raises(Exception) as ei:
        api().handoff_update(str(projs["w"]), 0, {"Objective": "x"})
    assert ei.value.code == "forbidden"
    assert not list(target.iterdir())


def test_git_facts_are_read_only(atlas_env, projs):
    w = projs["w"]
    g = ["git", "-C", str(w), "-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(w)], check=True)
    subprocess.run(g + ["commit", "-q", "--allow-empty", "-m", "init"], check=True)
    r = api().handoff_read(str(w))
    assert r["git_now"]["branch"] == "main" and len(r["git_now"]["commit"]) == 40 and r["git_now"]["dirty"] is None   # not computed: git status can run repo filters
    api().handoff_update(str(w), 0, {"Objective": "x"})
    assert api().handoff_read(str(w))["git_now"]["dirty"] is None
