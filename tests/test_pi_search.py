"""tests/test_pi_search.py — how the programs behind Pi's grep and find (rg, fd) are found, copied and offered."""
from types import SimpleNamespace

import pytest

from atlas_core import paths, platforms
from atlas_core.workers import contract, pi
from test_runner import env  # noqa: F401

EXE = ".exe" if platforms.WINDOWS else ""


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The user's own Pi folder, empty, and a PATH folder with no rg or fd."""
    pi_home = tmp_path / "pi-home"
    (pi_home / "bin").mkdir(parents=True)
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    return SimpleNamespace(pi_home=pi_home, empty=empty, agent=tmp_path / "agent")


@pytest.fixture
def run(env, tmp_path):
    """A Run the way tests/test_windows_worker.py builds one, plus its agent folder."""
    npm = paths.canonical(tmp_path / "npm")
    (npm / "node_modules" / "@x" / "pi" / "dist").mkdir(parents=True)
    (npm / "pi").write_text("stand-in")
    job = paths.canonical(tmp_path / "job")
    job.mkdir()
    (job / "work").mkdir()
    (job / "tmp").mkdir()
    (tmp_path / "path").mkdir()

    def make(**kw):
        return contract.Run(program=str(npm / "pi"), model="example-local", task="t", instructions="",
                            write=kw.pop("write", False), filesystem=kw.pop("filesystem", "read_only"),
                            cwd=paths.canonical(env.proj), job_dir=job, paths=env.paths, provider={},
                            env={"PATH": str(tmp_path / "path")}, mark="atlas.run." + "ab" * 16, **kw)
    return make


def test_the_pi_folder_comes_before_path(home):
    (home.pi_home / "bin" / f"rg{EXE}").write_bytes(b"o" * pi.STUB)
    (home.empty / f"rg{EXE}").write_bytes(b"p" * pi.STUB)
    assert pi.search_programs(str(home.empty))["rg"] == (home.pi_home / "bin" / f"rg{EXE}").resolve()


def test_fd_is_also_looked_for_under_its_other_name(home):
    fdfind = home.empty / f"fdfind{EXE}"
    fdfind.write_text("fd")
    fdfind.chmod(0o755)                      # shutil.which only answers for a file it may execute
    assert pi.search_programs(str(home.empty))["fd"] == fdfind.resolve()


def test_what_is_not_found_has_no_key(home):
    assert pi.search_programs(str(home.empty)) == {}


@pytest.mark.skipif(platforms.WINDOWS, reason="the mode bits of the copy are Unix")
def test_offer_search_copies_an_executable_and_names_the_tools(home):
    (home.pi_home / "bin" / "rg").write_text("rg")
    assert pi.offer_search(home.agent, str(home.empty)) == ("grep",)
    made = home.agent / "bin" / "rg"
    assert made.read_text() == "rg" and made.stat().st_mode & 0o111


@pytest.mark.skipif(platforms.WINDOWS, reason="the mode bits of the copy are Unix")
def test_a_failed_copy_leaves_no_half_behind(home, monkeypatch):
    (home.pi_home / "bin" / "rg").write_text("rg")

    def half(src, dst, **kw):
        pi.Path(dst).write_text("half")
        raise OSError("no")
    monkeypatch.setattr(pi.shutil, "copyfile", half)
    assert pi.offer_search(home.agent, str(home.empty)) == ()
    assert not (home.agent / "bin" / "rg").exists()


def test_a_program_over_64mb_is_not_offered(home):
    big = home.pi_home / "bin" / f"rg{EXE}"
    with big.open("ab") as f:
        f.truncate(64 * 1024 * 1024 + 1)
    assert pi.offer_search(home.agent, str(home.empty)) == ()
    assert not (home.agent / "bin" / "rg").exists()


def test_on_windows_only_an_exe_counts(home, monkeypatch):
    monkeypatch.setattr(pi.platforms, "WINDOWS", True)
    (home.pi_home / "bin" / "rg.exe").write_bytes(bytes(pi.STUB))
    (home.pi_home / "bin" / "fd.exe").write_bytes(bytes(pi.STUB - 1))                          # a stub of a package manager
    monkeypatch.setattr(pi.shutil, "which", lambda name, path=None: str(home.empty / name))   # on PATH, but not .exe
    assert pi.search_programs(str(home.empty)) == {n: (home.pi_home / "bin" / f"{n}.exe").resolve() for n in ("rg", "fd")}
    assert pi.offer_search(home.agent, str(home.empty)) == ("grep",)
    assert (home.agent / "bin" / "rg.exe").is_file()


@pytest.mark.parametrize("write,search,want", [
    (False, ("grep",), ["read", "grep", "ls"]),
    (True, ("grep",), ["read", "grep", "ls", "edit", "write"]),
    (False, ("find",), ["read", "find", "ls"]),
    (False, (), ["read", "ls"]),
    (True, pi.SEARCH, ["read", "grep", "find", "ls", "edit", "write"]),
])
def test_only_the_offered_search_tools_stay(write, search, want):
    argv = pi.options("pi", model="m", write=write, fs="project", search=search)
    assert argv[argv.index("--tools") + 1].split(",") == want


def test_fenced_offers_what_works(run, home, monkeypatch):
    (home.pi_home / "bin" / f"rg{EXE}").write_bytes(b"x" * pi.STUB)
    seen = {}
    monkeypatch.setattr(pi.bubble, "command", lambda keep, argv: seen.update(argv=argv) or ["bwrap"])
    pi.fenced(run(), home.agent)
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1].split(",") == ["read", "grep", "ls"]
    assert (home.agent / "bin" / f"rg{EXE}").is_file()


def test_fenced_copies_nothing_for_an_agent_without_tools(run, home, monkeypatch):
    (home.pi_home / "bin" / f"rg{EXE}").write_bytes(b"x" * pi.STUB)
    monkeypatch.setattr(pi.bubble, "command", lambda keep, argv: argv)
    pi.fenced(run(no_tools=True), home.agent)
    pi.fenced(run(filesystem="none"), home.agent)
    assert not home.agent.exists()


def test_boxed_offers_what_works(run, home, monkeypatch):
    (home.pi_home / "bin" / f"rg{EXE}").write_bytes(b"x" * pi.STUB)
    seen = {}

    def prepare(fence, target, env, area, *, inside_port=None):
        seen["argv"] = target
        return SimpleNamespace(places={})
    monkeypatch.setattr(pi.winfence, "prepare", prepare)
    pi.boxed(run(write=True, filesystem="workspace_write"), home.agent)
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1].split(",") == ["read", "grep", "ls", "edit", "write"]
    assert (home.agent / "bin" / f"rg{EXE}").is_file()


def test_boxed_copies_nothing_for_an_agent_without_tools(run, home, monkeypatch):
    (home.pi_home / "bin" / f"rg{EXE}").write_bytes(b"x" * pi.STUB)
    monkeypatch.setattr(pi.winfence, "prepare", lambda *a, **k: SimpleNamespace(places={}))
    pi.boxed(run(no_tools=True), home.agent)
    assert not home.agent.exists()
