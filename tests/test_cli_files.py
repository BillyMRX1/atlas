"""Every file that the user names on the command line is read in one place, and a wrong name is an answer, not a Python error."""
import ast
import json
from pathlib import Path

import pytest

from atlas_core import cli

BINARY = b"\xff\xfe\x00"


@pytest.fixture()
def draft(atlas_env, monkeypatch):
    monkeypatch.setattr(cli, "JSON", False)         # `--json` sets it for the whole process; put it back afterwards
    monkeypatch.setenv("ATLAS_HOME", str(atlas_env.root))
    assert cli.main(["agents", "create", "drafted", "--name", "Drafted", "--description", "A draft to change in a test."]) == 0


@pytest.mark.parametrize("pair,says", [("AGENT.md", "NAME-IN-THE-DRAFT=FILE"), ("=x", "NAME-IN-THE-DRAFT=FILE"), ("AGENT.md=", "NAME-IN-THE-DRAFT=FILE"),
                                       ("AGENT.md={here}", "directory"), ("AGENT.md={here}/none.md", "No such file"), ("AGENT.md={here}/bin", "UTF-8")])
@pytest.mark.parametrize("command", [["draft-files", "drafted"], ["create", "another", "--name", "n", "--description", "d"]])
def test_a_wrong_file_argument_is_explained(draft, tmp_path, capsys, command, pair, says):
    (tmp_path / "bin").write_bytes(BINARY)
    assert cli.main(["--json", "agents", *command, "--file", pair.format(here=tmp_path)]) == 2
    err = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert err["code"] == "invalid" and says in err["error"]


def test_a_right_file_argument_still_replaces_the_file(draft, tmp_path, capsys):
    (tmp_path / "new.md").write_text("# Drafted\n\nNew = text with an equals sign in its name too.\n")
    (tmp_path / "a=b.md").write_text("same")
    assert cli.main(["--json", "agents", "draft-files", "drafted", "--file", f"AGENT.md={tmp_path / 'new.md'}"]) == 0
    assert cli.main(["--json", "agents", "draft-files", "drafted", "--file", f"AGENT.md={tmp_path / 'a=b.md'}"]) == 0


@pytest.mark.parametrize("argv", [["agents", "create", "x", "--spec"], ["delegation", "plan"], ["contribution", "record", "p"], ["deliverable", "verify"]])
def test_a_file_that_is_not_json_is_explained(draft, tmp_path, capsys, argv):
    (tmp_path / "x.json").write_text("{nope")
    assert cli.main(["--json", *argv, str(tmp_path / "x.json")]) == 2
    assert "not valid JSON" in capsys.readouterr().err


def test_only_the_shared_reader_opens_named_files():
    """A command that reads its own file would bring the Python error back."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    readers = {f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
               for n in ast.walk(f) if isinstance(n, ast.Attribute) and n.attr in ("read_text", "read_bytes")}
    assert readers <= {"_named_text"}


def test_json_output_ends_with_the_call_that_asked_for_it(atlas_env, capsys):
    assert cli.main(["--json", "jobs"]) == 0 and json.loads(capsys.readouterr().out) == []
    assert cli.JSON is False
