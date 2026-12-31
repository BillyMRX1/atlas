"""The Linux sandbox: one `Fence` becomes one bubblewrap command line.

Every rule of the fence is kept, and anything that cannot be kept safely is refused (`SandboxUnavailable`). The command
line itself carries no environment: whoever starts it passes a complete, minimal one, because a command line can be read
by every user of the computer.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from .owned import SandboxUnavailable

_MARK = re.compile(r"[A-Za-z0-9.]{1,64}")
_LINK_DIRS = ("/bin", "/sbin", "/lib", "/lib64", "/lib32")
_TRY = ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf", "/etc/hosts", "/etc/localtime", "/etc/ld.so.cache",
        "/etc/ld.so.conf", "/etc/ld.so.conf.d", "/etc/alternatives", "/etc/ssl", "/etc/ca-certificates",
        "/etc/pki", "/etc/fonts")
_MODEL_SOCKET = "/run/atlas/model.sock"
_SYSTEM = Path("/usr")
_RELAY = str(Path(__file__).resolve().parent / "relay.py")
_ONLYRUN = str(Path(__file__).resolve().parent / "onlyrun.py")


def program() -> str | None:
    return shutil.which("bwrap")


def _text(value) -> str:
    """A value that can go on a command line: a string without a NUL character."""
    s = str(value)
    if "\0" in s:
        raise SandboxUnavailable(f"command line values cannot hold a NUL character: {s!r}")
    return s


def _path(value, *, must_exist: bool, what: str) -> Path:
    s = _text(value)
    p = Path(s)
    if not p.is_absolute():
        raise SandboxUnavailable(f"{what} is not an absolute path: {s}")
    if must_exist and not os.path.lexists(p):
        raise SandboxUnavailable(f"{what} does not exist: {s}")
    return p


def _not_too_broad(p: Path, what: str) -> None:
    """A rule about the whole system or over the user's home is a refusal, not a fence."""
    home = Path.home()
    if p == Path("/") or p == home or home == Path("/") or p in home.parents:
        raise SandboxUnavailable(f"{what} is too broad: {str(p)}")


def _sort_key(p: Path):
    return (len(p.parts), str(p))


def _at_or_below(p: Path, q: Path) -> bool:
    """Whether p is q or lies below it, compared by parts and not by text."""
    return p.parts[:len(q.parts)] == q.parts


def _views(fence: Fence) -> list[tuple[str, ...]]:
    """The fence's own rules as bwrap options, outer paths first, each path once, `closed` winning over everything."""
    home = Path.home()

    # every distinct path that carries a rule, with the strongest rule that names it
    rules: dict[Path, tuple[str, ...]] = {}

    def put(p: Path, rule: tuple[str, ...]) -> None:
        rules[p] = rule                                    # later puts win: closed last, then read_only, shown_as, write, read

    roots: list[Path] = []                                 # every path that already carries a rule that shows something
    views: list[tuple[Path, Path]] = []                    # the validated (place, source) of shown_as

    for p in fence.read:                                   # read: exists, not too broad; /usr is harmless, bind it again
        q = _path(p, must_exist=True, what="read path")
        _not_too_broad(q, "read path")
        roots.append(q)
        put(q, ("--ro-bind", str(q), str(q)))
    for p in fence.write:
        q = _path(p, must_exist=True, what="write path")
        _not_too_broad(q, "write path")
        roots.append(q)
        put(q, ("--bind", str(q), str(q)))
    for place, source in fence.shown_as.items():
        q = _path(place, must_exist=True, what="shown_as place")
        _not_too_broad(q, "shown_as place")
        s = _path(source, must_exist=True, what="shown_as source")
        opt = "--bind" if q in fence.writable_views else "--ro-bind"
        put(q, (opt, str(s), str(q)))
        roots.append(q)
        views.append((q, s))
    for p in fence.read_only:                              # as it sees it; it never shows something new
        q = Path(_text(p))
        if not q.is_absolute():
            raise SandboxUnavailable(f"read_only path is not an absolute path: {str(p)}")
        if not os.path.lexists(q):
            continue
        if not any(_at_or_below(q, r) for r in roots):
            continue                                       # it would show a folder that nothing else shows
        below = next(((pl, s) for pl, s in views if _at_or_below(q, pl) and q.parts != pl.parts), None)
        if below is None:
            if any(q.parts == pl.parts for pl, _ in views):
                continue                                   # the rule that shows the place already stands
            put(q, ("--ro-bind", str(Path(os.path.realpath(q))), str(q)))
            continue
        pl, source = below
        staged = source / q.relative_to(pl)                # below a shown_as place the source is the copy, never the real folder
        if os.path.lexists(staged):
            put(q, ("--ro-bind", str(staged.resolve()), str(q)))
    closed_mounted: list[Path] = []
    for p in fence.closed:
        q = Path(_text(p))
        if not q.is_absolute():
            raise SandboxUnavailable(f"closed path is not an absolute path: {str(p)}")
        _not_too_broad(q, "closed path")
        for place, source in fence.shown_as.items():       # a staged copy that does not hold it needs no mount point
            if place in q.parents and not os.path.lexists(source / q.relative_to(place)):
                break
        else:
            if not os.path.lexists(q):
                continue
            if q.is_dir():
                put(q, ("--perms", "0000", "--tmpfs", str(q)))
            else:
                put(q, ("--ro-bind", "/dev/null", str(q)))
            closed_mounted.append(q)

    return [rule for q in sorted(rules, key=_sort_key)
            if not any(q != c and _at_or_below(q, c) for c in closed_mounted)
            for rule in rules[q]]


def _system() -> list[str]:
    """The system, read-only: /usr and the link or folder names that resolve programs below it."""
    opt: list[str] = ["--ro-bind", "/usr", "/usr"]
    for name in _LINK_DIRS:
        p = Path(name)
        if p.is_symlink():
            opt += ["--symlink", os.readlink(p), name]
        elif p.is_dir():
            opt += ["--ro-bind", name, name]
    for name in _TRY:
        opt += ["--ro-bind-try", name, name]
    return opt


def _ro_bind(opt: list[str], bound: set[str], path: str) -> None:
    """Bind one path read-only so the sandbox can run it, and never the same path twice: `_system` binds `/usr` already, and a
    path that lies inside one of `bound` is there too."""
    p = Path(path)
    if p == _SYSTEM or _SYSTEM in p.parents:
        return
    if any(p == q or q in p.parents for q in map(Path, bound)):
        return
    bound.add(path)
    opt += ["--ro-bind", path, path]


def _bind_python(opt: list[str], bound: set[str], script: str) -> None:
    """The folder of Python that runs `script`, and the script itself: both `relay.py` and `onlyrun.py` need this.
    Written once, so a relay and the program limit together bind no path twice: `_ro_bind` knows what `_system`
    and the earlier bindings already hold."""
    _ro_bind(opt, bound, os.path.realpath(sys.base_prefix))
    _ro_bind(opt, bound, script)


def _relay_options(bound: set[str]) -> list[str]:
    """What the inner relay needs: the folder of Python that runs it, the relay itself, and the socket's place."""
    opt: list[str] = []
    _bind_python(opt, bound, _RELAY)
    opt += ["--ro-bind", "{relay}", "/run/atlas"]
    return opt


def command(fence: Fence, argv: list[str]) -> list[str]:
    """The bwrap command line that keeps every rule of `fence` while `argv` runs. Never a weaker sandbox."""
    exe = program()
    if exe is None:
        raise SandboxUnavailable("bubblewrap (bwrap) is not installed")
    if not _MARK.fullmatch(fence.mark):
        raise SandboxUnavailable(f"the mark is not a hostname-safe name: {fence.mark!r}")
    for a in argv:
        _text(a)
    cwd = _text(fence.cwd)
    if not Path(cwd).is_absolute():
        raise SandboxUnavailable(f"cwd is not an absolute path: {cwd}")

    opt = ["--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
           "--unshare-cgroup-try", "--disable-userns", "--die-with-parent", "--new-session",
           "--hostname", fence.mark, "--cap-drop", "ALL"]
    opt += _system()
    opt += ["--proc", "/proc", "--dev", "/dev", "--perms", "1777", "--tmpfs", "/tmp", "--perms", "0755", "--tmpfs", "/run"]
    bound: set[str] = set()
    if fence.model_port is not None:
        opt += _relay_options(bound)
    if fence.programs is not None:                  # the interpreter is bound before the views, as for the relay: a closed folder stays closed
        _bind_python(opt, bound, _ONLYRUN)
    opt += _views(fence)
    py = os.path.realpath(sys.executable)
    argv = list(map(_text, argv))
    if fence.programs is not None:                  # the limit stands inside, before any relay: onlyrun execs the program itself
        folders = [name for name in ("/usr", "/bin", "/lib", "/lib64") if os.path.isdir(name)]
        folders += [s for s in (_text(p) for p in fence.programs) if os.path.isdir(s) and s not in folders]
        argv = [py, "-I", "-S", _ONLYRUN, *dict.fromkeys(folders), "--", *argv]
    opt += ["--remount-ro", "/", "--chdir", cwd]

    if fence.model_port is None:
        return [exe, *opt, "--", *argv]
    tail = [py, "-I", "-S", _RELAY, "inner", str(fence.model_port), _MODEL_SOCKET, "--", *argv]
    inner = [exe, *opt, "--", *tail]
    return [py, "-I", "-S", _RELAY, "outer", str(fence.model_port), "--", *inner]
