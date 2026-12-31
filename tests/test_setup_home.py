"""HOME may point somewhere else than the account's own folder; the shareable report still names neither."""
import json
from pathlib import Path

from atlas_core import api, platforms
from test_setup import empty  # noqa: F401


def test_a_home_variable_that_is_not_the_accounts_folder(empty, monkeypatch, tmp_path):
    other = tmp_path / "another place"
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    monkeypatch.setenv("USERPROFILE", str(other))
    assert Path.home() == other
    api.init_home()
    said = json.dumps(api.shareable([{"check": "x", "detail": f"program at {other}/bin/x and {platforms.user_home()}/y and {empty}/z"}]), ensure_ascii=False)
    assert str(other) not in said and str(platforms.user_home()) not in said and str(empty) not in said and said.count("~") == 3
