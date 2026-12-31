"""`atlas review` finds what it claims to find, in files of any name, and its result is tied to one exact change."""
import json
import subprocess

import pytest

from atlas_core import api, codereview

KEY = "sk-" + "A1b2C3d4" * 5


def git(repo, *args):
    subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args), check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "a repo"
    (r / "tests").mkdir(parents=True)
    git(r, "init", "-q")
    for name, text in {"app.py": "def main():\n    return 1\n", "データ é.json": '{"a": 1}\n', "with space.py": "x = 1\n", "gone.py": "y = 1\n",
                       "old name.py": "a = 1\nb = 2\nc = 3\n", "tests/test_app.py": "def test_x():\n    assert True\n"}.items():
        (r / name).write_text(text, encoding="utf-8")
    git(r, "add", "-A"); git(r, "commit", "-qm", "one")
    return r


def found(repo, **k):
    return [(f["rule"], f["path"], f["line"]) for f in codereview.review(repo, **k)["findings"]]


# (what is written, what must be found)
DEFECTS = {
    "secret in a new file git does not know": ({"config.py": f"a = 1\nKEY = '{KEY}'\n"}, [("secret", "config.py", 2)]),
    "python that does not parse": ({"app.py": "def main():\n    return (1\n"}, [("does-not-parse", "app.py", 2)]),
    "json that does not parse": ({"データ é.json": '{"a": 1,}\n'}, [("does-not-parse", "データ é.json", 1)]),
    "conflict": ({"notes.md": "a\n<<<<<<< HEAD\nb\n=======\nc\n>>>>>>> other\n"}, [("merge-conflict", "notes.md", 2)]),
    "debugger": ({"with space.py": "x = 1\nbreakpoint()\n"}, [("left-over-debugger", "with space.py", 2)]),
    "test off": ({"tests/test_app.py": "import pytest\n\n@pytest.mark.skip\ndef test_x():\n    assert True\n"}, [("test-switched-off", "tests/test_app.py", 3)]),
    "tls": ({"app.py": "import requests\ndef main():\n    return requests.get('u', verify=False)\n"}, [("tls-check-off", "app.py", 3)]),
    "shell": ({"app.py": "import subprocess\ndef main(x):\n    subprocess.run(x, shell=True)\n"}, [("shell-command", "app.py", 3)]),
}
CLEAN = {
    "ordinary edit": {"app.py": "def main():\n    return 2\n"},
    "words in prose": {"README.md": "Never use shell=True or verify=False. `breakpoint()` stops.\n"},
    "a conditional skip": {"tests/test_app.py": "import pytest\n\n@pytest.mark.skipif(True, reason='x')\ndef test_x():\n    assert True\n"},
    "marked as intended": {"app.py": "import subprocess\nsubprocess.run('x', shell=True)  # atlas-review: ignore\n"},
    "heading underline": {"doc.md": "Title\n=======\n\ntext\n"},
}


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("name", DEFECTS)
def test_known_defects_are_found_at_their_line(repo, name, staged):
    files, expected = DEFECTS[name]
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8")
    if staged:
        git(repo, "add", "-A")
    assert found(repo, staged=staged) == expected


@pytest.mark.parametrize("name", CLEAN)
def test_clean_changes_are_left_alone(repo, name):
    for path, text in CLEAN[name].items():
        (repo / path).write_text(text, encoding="utf-8")
    assert found(repo) == []


def test_only_added_lines_count(repo):
    (repo / "app.py").write_text("import subprocess\nsubprocess.run('x', shell=True)\n")
    git(repo, "commit", "-qam", "two")
    (repo / "app.py").write_text("import subprocess\nsubprocess.run('x', shell=True)\n\n\ny = 1\n")
    assert found(repo) == [] and found(repo, base="HEAD~1") == [("shell-command", "app.py", 2)]


def test_every_kind_of_change_is_named_correctly(repo):
    (repo / "gone.py").unlink()
    git(repo, "mv", "old name.py", "neu ä.py")
    (repo / "sub" / "deep").mkdir(parents=True)
    (repo / "sub" / "deep" / "new.py").write_text("z = 1\n")
    e = codereview.review(repo)
    assert {(f["status"], f["path"]) for f in e["files"]} == {("D", "gone.py"), ("R", "neu ä.py"), ("A", "sub/deep/new.py")}
    assert "1 deletion(s)" in e["risk"]["reasons"] and "+z = 1" in e["diff"]
    git(repo, "add", "-A")
    assert {(f["status"], f["path"]) for f in codereview.review(repo, staged=True)["files"]} == {("D", "gone.py"), ("R", "neu ä.py"), ("A", "sub/deep/new.py")}


def test_a_repository_without_a_commit_can_be_reviewed(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "a.py").write_text("breakpoint()\n")
    assert found(tmp_path) == [("left-over-debugger", "a.py", 1)]


def test_looking_at_a_diff_runs_no_program_of_the_repository(repo, tmp_path):
    witness = tmp_path / "ran"
    git(repo, "config", "diff.external", f"touch '{witness}'")
    git(repo, "config", "diff.evil.textconv", f"touch '{witness}'; cat")
    (repo / ".gitattributes").write_text("*.py diff=evil\n")
    (repo / "app.py").write_text("x = 5\n")
    codereview.review(repo)
    assert not witness.exists()


def test_a_later_edit_makes_a_review_out_of_date(atlas_env, repo):
    (repo / "app.py").write_text("x = 2\n")
    first = api.local_review(str(repo))["change_id"]
    assert api.local_review(str(repo), expect=first)["up_to_date"] is True
    (repo / "untracked.txt").write_text("more\n")
    assert api.local_review(str(repo), expect=first)["up_to_date"] is False


def test_a_models_remarks_are_kept_apart_and_must_name_a_changed_line(repo):
    (repo / "app.py").write_text(f"KEY = '{KEY}'\n")
    e = codereview.review(repo)
    assert KEY not in codereview.model_task(e) and KEY not in json.dumps(e)
    r = codereview.read_remarks("Here is my review.\n- **high** | `app.py:1` | wrong for 0 | and 1\nlow | elsewhere.py:3 | guess\nmedium | app.py | no line\nhigh | app.py:1 | again\n", e)
    assert r == {"findings": [{"severity": "high", "path": "app.py", "line": 1, "message": "wrong for 0 | and 1"}], "unanchored": 2}
    assert codereview.read_remarks("NONE", e) == {"findings": [], "unanchored": 0}


def test_a_worker_reads_the_change_and_its_job_can_be_found(atlas_env, repo, monkeypatch):
    (repo / "app.py").write_text("def main():\n    return 1 / 0\n")
    from atlas_core import runner
    seen, text = {}, "app.py | praise | é\n" * 12_000 + "high | app.py:2 | divides by zero\n"      # longer than one read
    handle, _ = runner._store_result(atlas_env, "j_1", text, "", "")

    def run(agent, task, **k):
        seen.update(k, agent=agent, task=task)
        return runner._public({"status": "succeeded", "job_id": "j_1", "provider": "p", "observed_model": "m", "duration_s": 1, "handle": handle, "compact": "cut"})
    monkeypatch.setattr(api, "run", run)
    r = api.local_review(str(repo), agent="code-reviewer")
    assert r["model_review"]["findings"] == [{"severity": "high", "path": "app.py", "line": 2, "message": "divides by zero"}] and r["findings"] == []
    assert seen["readonly"] is True and "return 1 / 0" in seen["task"] and "Remarks by a model (m; unconfirmed)" in r["markdown"]
    monkeypatch.setattr(api, "run", lambda *a, **k: {"status": "failed", "error_category": "quota", "job_id": "j_2"})
    with pytest.raises(api.AtlasError, match="ended as 'failed'"):
        api.local_review(str(repo), agent="code-reviewer")
