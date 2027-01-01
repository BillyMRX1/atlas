"""dev/capabilities.toml is the one list of what works where, and nothing can be added or claimed beside it."""
import re

import pytest

from test_architecture import REPO, add, check, copy  # noqa: F401


@pytest.fixture
def repo(copy):
    (copy / "tests").symlink_to(REPO / "tests")
    return copy


def parity(repo, old=None, new=None, file="dev/capabilities.toml"):
    f = repo / file
    if old is not None:
        s = f.read_text(encoding="utf-8")
        assert s.count(old) >= 1, old
        f.write_text(s.replace(old, new, 1), encoding="utf-8")
    return check.run(repo)["parity"]


def test_the_repository_is_consistent(repo):
    assert parity(repo) == []


@pytest.mark.parametrize("old, new, says", [
    ('commands = ["checkpoint"]', "commands = []", "the command checkpoint has no entry"),
    ('"atlas_checkpoint", ', "", "the MCP tool atlas_checkpoint has no entry"),
    ('commands = ["checkpoint"]', 'commands = ["checkpoint", "run"]', "run stands in continuity and in local-workers"),
    ('commands = ["checkpoint"]', 'commands = ["checkpoint", "nothing"]', "there is no command nothing"),
    ('tools = ["atlas_checkpoint", ', 'tools = ["atlas_checkpoint", "atlas_none", ', "there is no MCP tool atlas_none"),
    ('windows = {class = "unsupported", why = "one environment per version"}', "", "runtime says nothing about windows"),
    ('class = "unsupported", why = "one environment per version"', 'class = "works", why = "x"', "runtime: works is no class"),
    ('class = "unsupported", why = "one environment per version"', 'class = "unsupported"', "runtime on windows needs a reason"),
    ('class = "unsupported", why = "one environment per version"', 'class = "native"', "runtime on windows claims native and names no test"),
    ('class = "unsupported", why = "one environment per version"', 'class = "ci", by = ["tests/test_nothing.py"]', "tests/test_nothing.py does not exist"),
    ('class = "unsupported", why = "one environment per version"', 'class = "ci", by = ["tests/test_release.py::test_nothing_at_all"]', "test_nothing_at_all does not exist"),
    ('id = "runtime"', 'id = "gui"', "gui stands there twice"),
])
def test_what_is_wrong_is_named(repo, old, new, says):
    found = parity(repo, old, new)
    assert any(says in x for x in found), found


def test_a_new_command_needs_an_entry(repo):
    f = repo / "core/atlas_core/cli.py"
    s = f.read_text(encoding="utf-8")
    m = re.search(r"^( +)(\w+ = )?add\(\"checkpoint\"", s, re.M)
    assert m
    f.write_text(s[:m.start()] + m[1] + 'add("teleport", help="x")\n' + s[m.start():], encoding="utf-8")
    assert any("the command teleport has no entry" in x for x in parity(repo))


def test_the_code_and_the_list_agree_about_harnesses(repo):
    """A harness that may start on a system must not be called unsupported there, and the other way round."""
    old = re.search(r'id = "cloud-workers".*?^(windows = .*?)$', (repo / "dev/capabilities.toml").read_text(encoding="utf-8"), re.M | re.S)[1]
    found = parity(repo, old, 'windows = {class = "ci", by = ["tests/test_worker_adapters.py"]}')
    assert any("cloud-workers claims ci on windows, but codex is not started there" in x for x in found), found
    parity(repo, 'windows = {class = "ci", by = ["tests/test_worker_adapters.py"]}', old)
    f = repo / "core/atlas_core/workers/__init__.py"
    s = f.read_text(encoding="utf-8")
    assert 'systems=("macos", "linux", "windows")' in s
    f.write_text(s.replace('systems=("macos", "linux", "windows")', 'systems=("macos", "linux")'), encoding="utf-8")
    assert any("local-workers claims ci on windows, but pi is not started there" in x for x in parity(repo)), parity(repo)
    f.write_text(s, encoding="utf-8")
    old = re.search(r'id = "local-workers".*?^(windows = .*?)$', (repo / "dev/capabilities.toml").read_text(encoding="utf-8"), re.M | re.S)[1]
    found = parity(repo, old, 'windows = {class = "unsupported", why = "not tried"}')
    assert any("local-workers is unsupported on windows, but pi is started there" in x for x in found), found

def test_the_page_says_the_same(repo):
    found = parity(repo, "| Web page", "| Web side", "docs/platforms.md")
    assert any("docs/platforms.md" in x and "--write-parity" in x for x in found), found
    check.write_parity(repo)
    assert parity(repo) == []
    table = (repo / "docs/platforms.md").read_text(encoding="utf-8")
    row = next(ln for ln in table.splitlines() if ln.startswith("| Web page"))
    assert row == "| Web page (`atlas gui`) | works | works (CI): starts and answers; not seen in a browser | works (CI): starts and answers; not seen in a browser |"
    row = next(ln for ln in table.splitlines() if "Workers with Codex" in ln)
    assert row.split(" | ")[1:3] == ["works", "not verified: Codex only: its sandbox, and a run with a stand-in (CI); no task with an account yet. Claude is refused"]
    assert row.split(" | ")[3].startswith("**no**: ")
    row = next(ln for ln in table.splitlines() if ln.startswith("| Several versions"))
    assert row.split(" | ")[2] == "not verified: in a container only (ARM)"


def test_a_page_without_the_marks_is_an_error(repo):
    assert any("docs/platforms.md" in x for x in parity(repo, "<!-- /parity -->", "", "docs/platforms.md"))
