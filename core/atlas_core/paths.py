"""Filesystem layout and safe path handling.

Two roots, never mixed:
* source: the installed Atlas code and what ships with it (schemas, defaults, templates, adapters,
  sandbox rules, GUI, the built-in skill). Read-only at run time, always taken from this code.
* root: the user's Atlas home ($ATLAS_HOME, else ~/.atlas): agents, skills, configuration, state.

`AtlasPaths` is the only place that knows the canonical layout. Every module
receives one instance, so tests can point Atlas at a disposable root and a
fake HOME without touching the real machine.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from . import platforms
from .platforms import is_link

_BUNDLED = Path(__file__).resolve().parent / "_dist"      # an installed package carries its resources inside itself
PACKAGED = _BUNDLED.is_dir()
REPO_ROOT = _BUNDLED if PACKAGED else Path(__file__).resolve().parents[2]
DEFAULT_HOME = ".atlas"


def use_home(folder: str) -> None:
    """`--home` of both programs: it wins over ATLAS_HOME, and everything this process starts inherits it."""
    os.environ["ATLAS_HOME"] = str(_absolute("--home", folder))


def _absolute(name: str, folder: str) -> Path:
    try:
        p = Path(folder).expanduser()
    except RuntimeError as e:                 # ~unknown-user
        raise PathError(f"{name}: {e}") from None
    if not folder or not p.is_absolute():
        raise PathError(f"{name} must be an absolute path, not {folder!r}: a relative one would mean another folder in every directory")
    _printable(name, folder)
    return p


def _printable(name: str, folder: str) -> None:
    if any(ord(c) < 32 or ord(c) == 127 or c == "`" for c in folder) or "<!--" in folder:
        raise PathError(f"{name} contains a control character, a backtick or '<!--', which cannot be written safely into other tools' settings")


class PathError(ValueError):
    """A path was rejected (traversal, absolute, symlink escape, protected)."""


@dataclass(frozen=True)
class AtlasPaths:
    root: Path                  # the Atlas home: everything that belongs to the user
    home: Path                  # HOME whose harness configs adapters manage
    source: Path = REPO_ROOT    # the installed code and its shipped resources

    @classmethod
    def from_env(cls) -> "AtlasPaths":
        for v in ("ATLAS_HOME", "ATLAS_TARGET_HOME"):
            if s := os.environ.get(v):
                _absolute(v, s)
        home = Path(os.environ.get("ATLAS_TARGET_HOME") or Path.home()).expanduser().resolve()
        root = Path(os.environ.get("ATLAS_HOME") or home / DEFAULT_HOME).expanduser().resolve()
        a, b = canonical(root), canonical(REPO_ROOT)          # on-disk spelling: macOS ignores letter case
        _printable("the Atlas home", str(a))                  # a link may lead to a folder with an unusable name
        if PACKAGED:                                          # the whole package and its environment are the program
            own = (canonical(REPO_ROOT.parent), canonical(Path(sys.prefix)))
            b = next((o for o in own if is_within(a, o)), b)
        if is_within(a, b) or is_within(b, a):
            raise PathError(f"the Atlas home ({root}) and the Atlas code ({REPO_ROOT}) must be separate folders")
        return cls(root=a, home=home)

    def command(self, rest: str) -> str:
        """The `atlas …` command to show a person. A home other than the standard one is named in it: the terminal
        where it is typed may not have ATLAS_HOME."""
        return ("atlas " if self.root == self.home / DEFAULT_HOME else f"atlas --home {platforms.quote(str(self.root))} ") + rest

    # shipped with the code
    @property
    def schemas(self) -> Path: return self.source / "schemas"
    @property
    def templates(self) -> Path: return self.source / "templates"
    @property
    def defaults(self) -> Path: return self.source / "defaults"
    @property
    def sandbox(self) -> Path: return self.source / "sandbox"
    @property
    def adapters(self) -> Path: return self.source / "integrations" / "adapters"
    @property
    def providers(self) -> Path: return self.source / "providers"
    @property
    def atlas_skill(self) -> Path: return self.source / "skills" / "atlas"

    # the stable place harnesses call: ~/.local/share/atlas/current when this code is the active release
    @property
    def runtime(self) -> Path:
        return Path(os.environ.get("ATLAS_RUNTIME_DIR") or self.home / ".local" / "share" / "atlas")
    @property
    def launch_root(self) -> Path:
        cur = self.runtime / "current"
        return cur if is_link(cur) and cur.resolve() == self.source.resolve() else self.source

    def program(self, name: str) -> Path:
        """What a harness starts: `atlas` or `atlas-mcp`. A package installs them next to its Python; elsewhere they are in bin/.
        On Windows pip and uv make an .exe; a managed release has only the .cmd files in bin/, and not every tool can start a .cmd."""
        if platforms.WINDOWS:
            exe, cmd = Path(sys.executable).parent / f"{name}.exe", self.launch_root / "bin" / f"{name}.cmd"
            return cmd if not PACKAGED and not exe.is_file() and cmd.is_file() else exe
        return Path(sys.executable).parent / name if PACKAGED else self.launch_root / "bin" / name

    # the user's content
    @property
    def agents(self) -> Path: return self.root / "agents"
    @property
    def skills(self) -> Path: return self.root / "skills"
    @property
    def global_skills(self) -> Path: return self.root / "skills" / "global"
    @property
    def mcp_registry(self) -> Path: return self.root / "mcp" / "registry.yaml"
    @property
    def tools_registry(self) -> Path: return self.root / "tools" / "registry.yaml"
    @property
    def config(self) -> Path: return self.root / "config"
    @property
    def schedules(self) -> Path: return self.root / "schedules"

    # private runtime state (git-ignored, mode 0700)
    @property
    def state(self) -> Path: return self.root / "state"
    @property
    def staging(self) -> Path: return self.state / "staging"
    @property
    def changes(self) -> Path: return self.state / "changes"
    @property
    def lifecycle(self) -> Path: return self.state / "agents"
    @property
    def versions(self) -> Path: return self.state / "versions"
    @property
    def ownership(self) -> Path: return self.state / "ownership.json"
    @property
    def jobs(self) -> Path: return self.state / "jobs"
    @property
    def results(self) -> Path: return self.state / "results"
    @property
    def scheduler(self) -> Path: return self.state / "scheduler"
    @property
    def backups(self) -> Path: return self.root / "backups"
    @property
    def logs(self) -> Path: return self.root / "logs"

    def ensure_private_dirs(self) -> None:
        for d in (self.state, self.staging, self.changes, self.lifecycle, self.versions,
                  self.jobs, self.results, self.backups, self.logs):
            d.mkdir(parents=True, exist_ok=True)
            platforms.make_private(d)


def safe_join(base: Path, rel: str | os.PathLike) -> Path:
    """Join a *relative* user/model supplied path under base, refusing escapes.

    Rejects absolute paths, '..' components, NUL bytes, and any existing symlink
    component that resolves outside base (symlink escape).
    """
    s = os.fspath(rel)
    if not s or "\x00" in s:
        raise PathError("empty or NUL path")
    p = Path(s)
    if p.is_absolute() or p.drive or p.root:        # Windows calls C:x and \x relative; both leave the folder
        raise PathError(f"absolute path not allowed: {s}")
    if any(part == ".." for part in p.parts):
        raise PathError(f"'..' not allowed: {s}")
    base_r = base.resolve()
    joined = base_r / p
    # walk existing components and verify none escapes through a symlink
    cur = base_r
    for part in p.parts:
        cur = cur / part
        if is_link(cur):
            try:
                target = cur.resolve()
            except OSError as e:        # Windows does not follow some links, for one in a session over SSH
                raise PathError(f"a link that this system does not follow: {s}") from e
            if not is_within(target, base_r):
                raise PathError(f"symlink escapes base: {s}")
    if not is_within(joined.resolve() if joined.exists() else joined, base_r):
        raise PathError(f"path escapes base: {s}")
    return joined


def opened_path(fd: int) -> Path | None:
    """The path of the file that is really open, whatever name led to it. None where the system cannot tell."""
    getpath = getattr(platforms.fcntl, "F_GETPATH", None)
    try:
        if platforms.WINDOWS:
            return Path(platforms.path_of(fd))
        if getpath is None:             # Linux keeps the answer in /proc
            return Path(os.readlink(f"/proc/self/fd/{fd}"))
        return Path(os.fsdecode(platforms.fcntl.fcntl(fd, getpath, bytes(1024)).split(b"\0", 1)[0]))
    except OSError:
        return None


def canonical(p: str | os.PathLike) -> Path:
    """The path as the filesystem itself spells it: symlinks resolved AND on-disk letter case.

    `Path.resolve()` keeps the caller's spelling, but macOS volumes ignore case, so
    `project/SECRET` would not match a rule for `project/secret`. Every authorization
    decision must compare canonical paths. A missing tail is kept as given."""
    path = Path(p).expanduser().resolve()
    if platforms.WINDOWS:           # resolve() already answers with the spelling on disk there
        return path
    tail: list[str] = []
    cur = path
    while True:
        try:
            fd = os.open(cur, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            real = _on_disk_spelling(cur)
            if real is not None or cur == cur.parent:
                return (real or cur).joinpath(*reversed(tail))
            tail.append(cur.name)
            cur = cur.parent
            continue
        try:
            cur = opened_path(fd) or cur
        finally:
            os.close(fd)
        return cur.joinpath(*reversed(tail))


def _on_disk_spelling(p: Path) -> Path | None:
    """Spelling of an existing but unreadable entry, via its (canonical) parent listing."""
    if not os.path.lexists(p) or p == p.parent:
        return None
    parent = canonical(p.parent)
    try:
        names = os.listdir(parent)
        st = os.lstat(p)
        for n in names:
            if n.casefold() == p.name.casefold():
                s = os.lstat(parent / n)
                if (s.st_dev, s.st_ino) == (st.st_dev, st.st_ino):
                    return parent / n
    except OSError:
        pass
    return parent / p.name


def is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_user_path(p: str | os.PathLike, home: Path) -> Path:
    """Expand ~ against the configured HOME (fixture-aware) and normalise."""
    s = os.fspath(p)
    if s == "~" or s.startswith(("~/", "~\\") if platforms.WINDOWS else "~/"):
        s = str(home) + s[1:]
    return Path(os.path.abspath(s))


def program_root(paths: AtlasPaths) -> Path:
    """Everything that is the running program: the checkout or release, or a package's whole Python environment."""
    return canonical(Path(sys.prefix)) if PACKAGED else canonical(paths.source)
