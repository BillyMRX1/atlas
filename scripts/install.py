#!/usr/bin/env python3
"""Installs Atlas for your user account from this folder. No administrator, no change to your shell or your AI tools.

It shows its plan and asks before it does anything. It uses uv if you have it, otherwise a Python environment of its own.
Your Atlas home (~/.atlas) is never touched, neither by installing nor by removing.

  install.py --plan        only show what would happen
  install.py               install, or replace the Atlas that is installed with uv or by this script; the plan says which
  install.py --uninstall   remove the program, keep your home
Exit code: 0 done; 1 something failed; 2 not done, and why; 3 something is missing on this computer."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"
SOURCE = Path(__file__).resolve().parents[1]
PINS = SOURCE / "scripts" / "constraints.txt"
EXE, SCRIPTS = (".exe", "Scripts") if WINDOWS else ("", "bin")
OWN = (Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") if WINDOWS else Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")) / "atlas-app"
BIN = Path.home() / ".local" / "bin"            # where a link is made on macOS and Linux
TESTED = (3, 12), (3, 15)                     # from, and before
MARK = "installed-by-atlas-install-py"


class Stop(Exception):
    def __init__(self, text: str, code: int = 2):
        super().__init__(text)
        self.code = code


def run(argv: list, quiet: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run([str(a) for a in argv], capture_output=quiet, text=True, encoding="utf-8", errors="replace")


def answers(program: Path) -> str | None:
    """The version, if this program is this Atlas. Other products have a command of the same name."""
    try:
        r = subprocess.run([str(program), "--json", "version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL)
        said = json.loads(r.stdout)
        return said["version"] if {"interface", "installed_as"} & set(said) else None        # 0.1.0a1 knew only the second
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None


def on_path() -> list[Path]:
    found = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        f = shutil.which("atlas", path=d) if d else None
        if f and not any(os.path.samefile(f, x) for x in found):
            found.append(Path(f))
    return found


class Uv:
    name = "uv"

    def __init__(self, program: str):
        self.uv = program
        said = run([program, "tool", "dir", "--bin"], quiet=True).stdout.strip()
        if not said:
            raise Stop(f"{program} does not say where it puts programs; update uv, or use --method venv", 3)
        self.bin = Path(said)

    @property
    def atlas(self) -> Path: return self.bin / f"atlas{EXE}"

    def present(self) -> bool:
        return bool(re.search(r"^atlas-core\b", run([self.uv, "tool", "list"], quiet=True).stdout, re.M))

    def steps(self, source: Path, present: bool) -> list[list]:
        # --force replaces the programs of an earlier Atlas; without one, uv refuses to overwrite a foreign program
        return [[self.uv, "tool", "install", "--python", ">={}.{},<{}.{}".format(*TESTED[0], *TESTED[1]), "--constraints", PINS, *(["--reinstall", "--force"] if present else []), source]]

    def removal(self) -> list[list]:
        return [[self.uv, "tool", "uninstall", "atlas-core"]]

    def after(self) -> None: pass
    def path_help(self) -> str: return f"run `uv tool update-shell` (it adds {self.bin} to your PATH), then open a new terminal"


class Venv:
    name = "venv"
    bin = OWN / SCRIPTS

    @property
    def atlas(self) -> Path: return self.bin / f"atlas{EXE}"

    def present(self) -> bool: return (OWN / MARK).is_file()

    def steps(self, source: Path, present: bool) -> list[list]:
        if OWN.exists() and not present and any(OWN.iterdir()):
            raise Stop(f"{OWN} exists and was not made by this script; look at it, then move it away")
        make = [] if present else [[sys.executable, "-m", "venv", OWN]]
        return [*make, [self.bin / f"python{EXE}", "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "--constraint", PINS, source]]

    def after(self) -> None:
        (OWN / MARK).write_text("Made by Atlas's scripts/install.py, which can also remove it.\n", encoding="utf-8")
        if WINDOWS:
            return
        BIN.mkdir(parents=True, exist_ok=True)
        for name in ("atlas", "atlas-mcp"):
            link = BIN / name
            if link.is_symlink() and not link.exists() and OWN in Path(os.readlink(link)).parents:
                link.unlink()                    # one of ours that leads nowhere
            if not os.path.lexists(link):
                link.symlink_to(self.bin / name)
            elif not (link.is_symlink() and link.resolve() == (self.bin / name).resolve()):
                print(f"left alone: {link} is another program")

    def removal(self) -> list[list]: return []

    def remove(self) -> None:
        for name in ("atlas", "atlas-mcp"):
            link = BIN / name
            if not WINDOWS and link.is_symlink() and OWN.resolve() in link.resolve().parents:
                link.unlink()
        shutil.rmtree(OWN)

    def path_help(self) -> str:
        if WINDOWS:
            return f"add {self.bin} to your user PATH (Settings > search for 'environment variables' > Path > New), then open a new terminal"
        return f"add {BIN} to your PATH in your shell's settings file, then open a new terminal"


def choose(wanted: str):
    uv = shutil.which("uv")
    ways = [Uv(uv)] if uv and wanted != "venv" else []
    ways += [Venv()] if sys.version_info >= TESTED[0] or Venv().present() else []
    have = [w for w in ways if w.present()]
    if wanted != "auto":
        ways = [w for w in ways if w.name == wanted]
        if not ways:
            raise Stop(f"--method {wanted} is not possible here: " + ("uv is not installed" if wanted == "uv" else "this Python is older than 3.12"), 3)
        if have and have[0].name != wanted:
            raise Stop(f"Atlas is already installed with {have[0].name}; remove that first (--uninstall), or leave out --method")
    if have:
        return have[0], True
    if not ways:
        raise Stop("Python 3.12 or later, or uv, is needed. See https://docs.astral.sh/uv/getting-started/installation/ or https://www.python.org/downloads/", 3)
    return ways[0], False


def source_version(source: Path) -> str:
    if source.is_dir():
        m = re.search(r'^name = "atlas-core"\nversion = "([^"]+)"', (source / "pyproject.toml").read_text(encoding="utf-8").replace("\r\n", "\n"), re.M) if (source / "pyproject.toml").is_file() else None
    else:
        m = re.match(r"atlas_core-([^-]+)-py3-none-any\.whl$", source.name) if source.is_file() else None
    if not m:
        raise Stop(f"{source} is neither this repository nor an atlas_core wheel")
    return m[1]


def agree(a) -> None:
    if a.yes:
        return
    if not sys.stdin.isatty():
        raise Stop("nothing was done. This needs a yes: run it in a terminal, or add --yes after you have read the plan")
    if input("\nGo ahead? [y/N] ").strip().lower() != "y":
        raise Stop("cancelled; nothing was done")


def show(steps: list[list]) -> None:
    for s in steps:
        print("  " + " ".join(f'"{x}"' if " " in str(x) else str(x) for x in s))


def install(a) -> int:
    source = (a.wheel or SOURCE).resolve()
    new = source_version(source)
    way, present = choose(a.method)
    old = answers(way.atlas) if present else None
    steps = way.steps(source, present)
    print(f"Atlas {new} from {source}\n" + (f"replaces Atlas {old or '(damaged)'} installed with {way.name}" if present else f"is installed with {way.name} into your user account"))
    print("Python packages come from PyPI in the versions that scripts/constraints.txt names." + (" uv may download a Python." if way.name == "uv" else ""))
    if way.name == "venv" and sys.version_info >= TESTED[1]:
        print(f"note: Atlas was not tested with Python {sys.version_info[0]}.{sys.version_info[1]}; if something fails, use 3.12 to 3.14, or uv")
    for other in on_path():
        if not (way.atlas.exists() and os.path.samefile(other, way.atlas)):
            print(f"note: {other} is another program called atlas. It stays, and it was not started. The one that comes first in PATH answers to the short name.")
    print("Your home ~/.atlas, your shell and your AI tools are not changed. Commands:")
    show(steps)
    if a.plan:
        print("(plan only: nothing was done)")
        return 0
    agree(a)
    for s in steps:
        if run(s).returncode:
            missing = way.name == "venv" and sys.platform == "linux" and s[1:3] == ["-m", "venv"]
            raise Stop("the command above failed; its message says why." + (" On Debian and Ubuntu, `sudo apt install python3-venv` provides what is missing." if missing else "")
                       + (" The earlier Atlas may be incomplete: run this again when the cause is gone." if present else ""), 1)
    way.after()
    got = answers(way.atlas)
    if got != new:
        raise Stop(f"installed, but {way.atlas} answers with {got}, not {new}", 1)
    first = shutil.which("atlas")
    direct = first and os.path.realpath(first) == os.path.realpath(way.atlas)
    command = "atlas" if direct else f'& "{way.atlas}"' if WINDOWS else f'"{way.atlas}"'
    print(f"\nInstalled: Atlas {got}\nProgram:   {way.atlas}")
    if not direct:
        print(f"`atlas` in this terminal starts {first or 'nothing yet'}. To use the short name, {way.path_help()}.")
    print(f"Next:      {command} setup            finish the installation\n           {command} setup --verify   try it out in a throwaway home")
    return 0


def uninstall(a) -> int:
    uv = shutil.which("uv")
    have = [w for w in ([Uv(uv)] if uv else []) + [Venv()] if w.present() and a.method in ("auto", w.name)]
    if not have:
        raise Stop("no Atlas installed with uv or by this script was found; nothing was done")
    print("Removes the Atlas program, installed with " + " and ".join(w.name for w in have) + ". Your home ~/.atlas stays.")
    print("If AI tools are connected to it, run `atlas uninstall --dry-run`, then `atlas uninstall --apply` first: it removes Atlas's entries from them.")
    show([s for w in have for s in w.removal()] + [["delete", OWN] for w in have if w.name == "venv"])
    if a.plan:
        print("(plan only: nothing was done)")
        return 0
    agree(a)
    for w in have:
        if any(run(s).returncode for s in w.removal()):
            raise Stop("the command above failed", 1)
        if w.name == "venv":
            w.remove()
    print("Removed. Your home ~/.atlas is still there; delete it yourself only if you want to lose your agents, skills and settings.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", action="store_true", help="only show what would happen")
    ap.add_argument("--yes", action="store_true", help="do not ask")
    ap.add_argument("--uninstall", action="store_true", help="remove the program, keep the home")
    ap.add_argument("--method", choices=["auto", "uv", "venv"], default="auto")
    ap.add_argument("--wheel", type=Path, help="install this atlas_core wheel instead of the folder")
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    try:
        return uninstall(a) if a.uninstall else install(a)
    except Stop as e:
        print(f"install: {e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        return 2
    except OSError as e:
        print(f"install: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
