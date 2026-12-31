"""The rules of dev/architecture.toml hold, and each of them really catches what it is for."""
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("atlas_dev_check", REPO / "dev" / "check.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def test_the_repository_keeps_its_own_rules():
    assert {k: v for k, v in check.run().items() if v} == {}


@pytest.fixture
def copy(tmp_path):
    for d in ("core/atlas_core", "dev", "docs"):
        shutil.copytree(REPO / d, tmp_path / d, ignore=shutil.ignore_patterns("__pycache__", "_dist"))
    for f in ("pyproject.toml", *(p.name for p in REPO.glob("*.md"))):
        shutil.copy2(REPO / f, tmp_path / f)
    return tmp_path


def add(copy, module, text):
    f = copy / "core" / "atlas_core" / f"{module}.py"
    f.write_text((f.read_text() if f.exists() else "") + "\n" + text + "\n")


@pytest.mark.parametrize("module, text, kind, says", [
    ("fsutil", "def f():\n    from . import config", "structure", "fsutil (foundation) must not import config (rules)"),
    ("resolver", "from . import runner", "structure", "import cycle between"),
    ("sched/quota", "from .. import api", "structure", "must not import api"),
    ("helpers", "X = 1", "structure", "a new module needs a group"),
    ("api", "from . import continuity", "optional parts", "loads the optional continuity whenever"),
    ("skills", "import requests", "packages", "requests is no known dependency"),
    ("skills", "import fastmcp", "packages", "fastmcp is used only by gateway"),
    ("api", "from .runner import _finish", "private names", "imports the private name _finish"),
    ("api", "from . import runner as r\ndef f():\n    r._finish()", "private names", "uses the private name r._finish"),
    ("runner", "def f(pid):\n    import os\n    os.killpg(pid, 9)", "one owner for each rule", '"Ending processes" belongs to owned'),
    ("runner", "def f(executor):\n    return executor == 'pi'", "one owner for each rule", '"Names of harnesses in the engine" belongs to workers'),
    ("runner", 'OVER = ("failed", "timeout", "lost")', "one owner for each rule", "belongs to job_states"),
    ("skills", 'def over(rec):\n    return rec["status"] in ("succeeded", "failed", "timeout", "cancelled")', "one owner for each rule", "belongs to job_states"),
    ("skills", 'OVER = {"lost", "failed"}', "one owner for each rule", "belongs to job_states"),
    ("api", "import atlas_core.runner as r\ndef f():\n    r._finish()", "private names", "uses the private name r._finish"),
    ("api", "def f():\n    import atlas_core.runner\n    atlas_core.runner._finish()", "private names", "uses the private name atlas_core.runner._finish"),
    ("skills", "import sys\nMAC = sys.platform == 'darwin'", "one owner for each rule", "belongs to platforms"),
])
def test_a_violation_is_found(copy, module, text, kind, says):
    add(copy, module, text)
    found = check.run(copy)[kind]
    assert any(says in x for x in found), found


def test_prose_is_not_mistaken_for_code(copy):
    add(copy, "skills", '# never os.killpg( here\ndef f():\n    """Not even os.killpg( in here."""')
    assert check.run(copy)["one owner for each rule"] == []


def test_a_lost_operation_or_parameter_is_found(copy):
    api = copy / "core" / "atlas_core" / "api.py"
    text = api.read_text()
    assert "\ndef preview_delivery(" in text
    api.write_text(text.replace("\ndef preview_delivery(", "\ndef preview_delivery_2("))
    assert any("operations lost preview_delivery" in x for x in check.run(copy)["interface"])


@pytest.mark.parametrize("module, old, new, says", [
    ("cli", '("enable", "disable", "archive", "delete")', '("enable", "disable", "archive")', "commands lost agents delete"),      # declared in a loop
    ("cli", 'ssp.add_parser("show"', 'ssp.add_parser("display"', "commands lost skills show"),                                      # `agents show` is still there
    ("cli_schedule", 'sp.add_parser("pause")', 'sp.add_parser("wait")', "commands lost schedule pause"),
    ("api", "def get_skill(skill_id: str, full: bool = False)", "def get_skill(skill_id: str, full: bool = True)", "full=True, was False")])
def test_a_command_or_default_that_changed_is_found(copy, module, old, new, says):
    f = copy / "core" / "atlas_core" / f"{module}.py"
    text = f.read_text()
    assert text.count(old) == 1
    f.write_text(text.replace(old, new))
    found = check.run(copy)["interface"]
    assert any(says in x for x in found), found


def test_the_promised_commands_are_those_that_the_program_has():
    import argparse
    from atlas_core import cli

    def walk(parser, path=""):
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                for name, p in a.choices.items():
                    yield f"{path} {name}".strip()
                    yield from walk(p, f"{path} {name}".strip())
    assert sorted(walk(cli.build())) == json.loads((REPO / "dev" / "interface.json").read_text())["commands"]


def test_imports_for_type_checkers_are_no_imports(copy):
    add(copy, "cli", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import continuity")
    assert check.run(copy)["optional parts"] == []


def test_a_rule_for_some_groups_that_matches_nothing_is_an_error(copy):
    f = copy / "core" / "atlas_core" / "workers" / "__init__.py"
    f.write_text(f.read_text().replace('"pi"', '"p" "i"').replace('"claude"', '"c" "laude"').replace('"codex"', '"c" "odex"').replace('"antigravity"', '"a" "ntigravity"'))
    assert any("Names of harnesses" in x and "no longer protects" in x for x in check.run(copy)["one owner for each rule"])


def test_a_dead_link_and_a_dead_name_are_found(copy):
    f = copy / "docs" / "maintaining.md"
    f.write_text(f.read_text() + "\nSee [x](nowhere.md), `core/atlas_core/gone.py` and `runner.no_such_thing`.\n")
    found = " ".join(check.run(copy)["documents"])
    assert "nowhere.md" in found and "gone.py" in found and "runner has no no_such_thing" in found


def test_a_rule_or_exception_that_protects_nothing_is_an_error(copy):
    f = copy / "dev" / "architecture.toml"
    f.write_text(f.read_text() + '\n[[rule]]\nname = "Nothing"\nowner = "redact"\npattern = "zzz_never"\n\n[[exception]]\nfrom = "agents"\nto = "sched"\nwhy = "none"\n')
    found = check.run(copy)
    assert any("no longer protects" in x for x in found["one owner for each rule"]) and any("not used any more" in x for x in found["structure"])


def test_the_command_works_and_large_is_only_advice(capsys):
    assert check.main(["--advice", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert not any(out["errors"].values()) and out["advice"]
