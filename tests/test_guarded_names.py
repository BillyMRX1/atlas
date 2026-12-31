"""Other spellings of a guarded name: Windows reads them as the same folder."""
import pytest

from atlas_core import staging


@pytest.mark.parametrize("name", [".git", ".GIT", ".git.", ".git ", ".git. .", "git~1", "GIT~12", ".git::$INDEX_ALLOCATION", ".claude.", ".claude::$DATA", "gitmod~1", "claude~1", "CLAUDE~3", "HUSKY~1"])
def test_a_guarded_name_in_another_spelling(name):
    assert staging.guarded(f"sub/{name}/hooks/x") and staging.guarded(name)
    assert staging._topmost(f"sub/{name}/hooks/x") == f"sub/{name}"


@pytest.mark.parametrize("name", ["git", "git~", "git~x", ".gitignore", ".github", "a.git", "my.claude", "claude", "backup~1", "notes.", "x:y", "a git", "~1", "digit~1"])
def test_other_names_stay_free(name):
    assert not staging.guarded(f"sub/{name}/x")
