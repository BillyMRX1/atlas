"""local code review regressions.

Disposable synthetic git repositories only; no network, no model, no global git config changes.
"""
import subprocess

import pytest

from atlas_core import api, codereview


def _git(repo, *args):
    subprocess.run(("git", "-C", str(repo), *args), check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "test@localhost")
    _git(r, "config", "user.name", "test")
    (r / "app.py").write_text("def main():\n    return 1\n")
    (r / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    return r


def test_clean_repo_has_nothing_to_review(repo):
    evidence = codereview.review(repo)
    assert evidence["file_count"] == 0
    assert evidence["risk"]["level"] == "none"


def test_ordinary_change_is_low_or_medium_risk(repo):
    (repo / "app.py").write_text("def main():\n    return 2\n")
    evidence = codereview.review(repo)
    assert evidence["file_count"] == 1
    assert evidence["risk"]["level"] in ("low", "medium")
    assert evidence["risk"]["test_only"] is False


def test_sensitive_path_raises_risk(repo):
    (repo / ".env").write_text("SECRET=1\n")
    _git(repo, "add", "-A")
    evidence = codereview.review(repo, staged=True)
    assert any(".env" in p for p in evidence["risk"]["sensitive_paths"])
    assert evidence["risk"]["score"] >= 3
    assert evidence["risk"]["level"] in ("medium", "high")


def test_dependency_change_is_flagged(repo):
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\ndependencies = ['new>=1']\n")
    evidence = codereview.review(repo)
    assert evidence["risk"]["dependency_paths"] == ["pyproject.toml"]
    assert any("dependency" in r for r in evidence["risk"]["reasons"])


def test_secret_looking_diff_content_is_masked_before_storage(repo):
    (repo / "leak.py").write_text('KEY = "sk-' + "A1b2C3d4" * 5 + '"\n')
    _git(repo, "add", "-A")  # staged so the diff carries the new file's content
    evidence = codereview.review(repo)
    assert evidence["secret_looking_lines_masked"] >= 1
    assert "sk-" + "A1b2C3d4" * 5 not in evidence["diff"]
    assert codereview.redact.MASK in evidence["diff"] or "[REDACTED]" in evidence["diff"]


def test_test_only_change_is_labelled(repo):
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_x():\n    assert True\n")
    evidence = codereview.review(repo)
    assert evidence["risk"]["test_only"] is True


def test_commit_range_review(repo):
    (repo / "app.py").write_text("def main():\n    return 3\n")
    _git(repo, "commit", "-qam", "change")
    evidence = codereview.review(repo, base="HEAD~1")
    assert evidence["scope"] == "commits since HEAD~1"
    assert evidence["file_count"] == 1
    assert "app.py" in evidence["stat"]


def test_non_repo_is_rejected_honestly(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(codereview.ReviewError) as ei:
        codereview.review(plain)
    assert ei.value.code == "not_a_repo"


def test_invalid_base_revision_is_rejected(repo):
    with pytest.raises(codereview.ReviewError) as ei:
        codereview.review(repo, base="; rm -rf /")
    assert ei.value.code == "invalid"


def test_markdown_render_states_scope_and_no_model_claim(repo):
    (repo / "app.py").write_text("x = 1\n")
    evidence = codereview.review(repo)
    md = codereview.render_review_markdown(evidence)
    assert md.startswith("# Local code review")
    assert "Risk level" in md
    assert "no model reviewed these changes" in md


def test_api_local_review_returns_markdown(atlas_env, repo):
    (repo / "app.py").write_text("y = 2\n")
    r = api.local_review(str(repo))
    assert "# Local code review" in r["markdown"]
    assert r["schema"] == "atlas-local-review/1"