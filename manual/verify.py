#!/usr/bin/env python3
"""Checks this Atlas package on this computer and leaves one evidence archive. Standard library only; Python 3.12 or later.

Everything happens in a new temporary folder: its own Python environment, Atlas home and user folder. It installs nothing for the
computer or your account, needs no administrator, registers no service, starts no model and does not read your ~/.atlas.
It also tries the sandbox of this system with harmless files of its own.
Python packages are downloaded from PyPI unless --wheels names a folder that has them.

PASSED   checked here, and right          FAILED   checked here, and wrong          BLOCKED  could not be checked here
Exit code: 0 the core checks passed; 1 something failed; 3 nothing failed, but a core check was blocked.
usage: verify.py [--out FOLDER] [--wheels FOLDER] [--with-pi] [--keep] [--at-desktop]"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import runpy
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import tomllib
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import own

WINDOWS = sys.platform == "win32"
SYSTEM = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
SCRIPTS, EXE = ("Scripts", ".exe") if WINDOWS else ("bin", "")
rows, logs = [], {}
PI = "@earendil-works/pi-coding-agent@1.12.0"
# The programs behind Pi's grep and find, for a Windows computer that has none: address, SHA-256, and the one file of it that is used
SEARCH = {"rg.exe": ("https://github.com/BurntSushi/ripgrep/releases/download/16.0.0/ripgrep-16.0.0-x86_64-pc-windows-msvc.zip", "f418ae83e63046a94a7b5f3a44bf3a169f66e689164856ecee02547131c73931"),
          "fd.exe": ("https://github.com/sharkdp/fd/releases/download/v10.5.2/fd-v10.5.2-x86_64-pc-windows-msvc.zip", "7edac75ef96b7e9a01ebb251a21ee86ea365a09adcfb865f1ec3346a906153b6")}


def rules_for(*temps) -> list[tuple[str, int, str]]:
    """Everything personal as (regular expression, flags, replacement), in the order clean() replaces it."""
    out: list[tuple[str, int, str]] = []
    for t in temps:
        for form in {str(t), str(t).replace("\\", "\\\\"), Path(t).as_posix()}:
            out.append((re.escape(form), 0, "<TEMP>"))
    home = str(Path.home())
    for form in {home, home.replace("\\", "\\\\"), Path(home).as_posix()}:
        out.append((re.escape(form), 0, "<HOME>"))
    for private in {Path.home().name, os.environ.get("USERNAME", ""), os.environ.get("USER", ""), platform.node(), platform.node().split(".")[0]}:
        if len(private) > 2:
            out.append((re.escape(private), re.IGNORECASE, "<PRIVATE>"))
    return out


def clean(text: str, *temps) -> str:
    """Nothing personal leaves this computer: no user name, no computer name, no home path."""
    for pattern, flags, replacement in rules_for(*temps):
        text = re.sub(pattern, replacement, text, flags=flags)
    return text


def report(name, state, detail="", core=True):
    rows.append({"check": name, "state": state, "core": core, "detail": detail})
    print(f"{state:<8} {name}" + (f": {detail}" if detail else ""), flush=True)
    return state == "PASSED"


def required(system: str, table: dict) -> tuple[list[str], list[str]]:
    """The ids one system must pass, in two sorted lists: the sandbox's own tests, and those that need the real Pi."""
    ids = list(dict.fromkeys((table.get(system) or {}).get("required") or []))
    pi = sorted(i for i in ids if i.startswith("tests/test_real_pi.py::"))
    rest = sorted(i for i in ids if not i.startswith("tests/test_real_pi.py::") and "::test_the_real_codex_" not in i)      # that one: on GitHub only
    return rest, pi


def judge(problems: list[str], found: dict[str, str], ids: list[str]) -> tuple[str, str]:
    """The state and a detail for the gate's problems, what pytest recorded and what the system must pass."""
    def short(ident: str) -> str:
        return ident.partition("::")[2] or ident

    if not ids:
        return "BLOCKED", "this system names no required sandbox test"
    missing = [i for i in ids if i not in found]
    bad = [i for i in ids if found.get(i) == "failed"]
    if not bad and not missing:
        bad = [p for p in problems if "failed" in p]
    left = [i for i in ids if found.get(i) != "passed"]
    if not bad and not missing and not left:
        return "PASSED", f"{len(ids)} required tests ran and passed"
    if bad:
        return "FAILED", f"{len(bad)} of {len(ids)} failed: " + ", ".join(short(b) for b in bad[:3])
    return "BLOCKED", f"{len(left)} of {len(ids)} could not be tried: " + ", ".join(short(l) for l in left[:3])


def desktop_session() -> dict:
    """Whether a person sees this session, from Windows itself: {"visible", "id"}. The window station of this process shows WSF_VISIBLE
    (dwFlags & 1) at the desktop of a person; ProcessIdToSessionId names the session of this process. Raises OSError when a call fails."""
    import ctypes
    from ctypes import byref, c_void_p

    class USEROBJECTFLAGS(ctypes.Structure):
        """USEROBJECTFLAGS: three fields, 12 bytes; WSF_VISIBLE (1) marks the station of a real desktop session of a person."""
        _fields_ = [("fInherit", ctypes.c_int), ("fReserved", ctypes.c_int), ("dwFlags", ctypes.c_uint32)]

    k, u = (ctypes.WinDLL(name, use_last_error=True) for name in ("kernel32", "user32"))
    u.GetProcessWindowStation.restype = c_void_p
    u.GetUserObjectInformationW.argtypes = (c_void_p, ctypes.c_int, c_void_p, ctypes.c_uint32, c_void_p)
    flags = USEROBJECTFLAGS()
    station = u.GetProcessWindowStation()
    if not station or not u.GetUserObjectInformationW(station, 1, byref(flags), ctypes.sizeof(flags), None):
        raise OSError(ctypes.get_last_error(), "ask whether a person sees this session")
    sid = ctypes.c_ulong(0)
    if not k.ProcessIdToSessionId(os.getpid(), byref(sid)):
        raise OSError(ctypes.get_last_error(), "ask which session this is")
    return {"visible": bool(flags.dwFlags & 1), "id": sid.value}


def seat(system: str, session: dict) -> tuple[str, str] | None:
    """What the row "a session with a desktop" says, or None when the system has no such row. session is what desktop_session() found,
    or {"error": ...} when one of its calls failed; ATLAS_KIT_STARTED is read from os.environ, which private_env does not carry."""
    if system != "windows":
        return None
    if session.get("error"):
        return "BLOCKED", str(session["error"])
    if session.get("visible") and session.get("id"):
        how = "a task over a connection" if os.environ.get("ATLAS_KIT_STARTED") == "task" else "a person"
        return "PASSED", f"session {session['id']}, started by {how}"
    return "BLOCKED", "no person sees this session; start the kit at the desktop, or with --at-desktop while you are logged in there"


def admin(system: str) -> bool:
    """True when this check runs with administrator rights; only Windows has this question."""
    if system != "windows":
        return False
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def bring_pi(run, base: Path, path: str) -> str | None:
    """Brings the real Pi into base/pi with a private npm cache; the new PATH that starts with it,
    or None when no Pi could come. Nothing is called when node or npm is missing."""
    npm = shutil.which("npm")
    if shutil.which("node") is None or npm is None:
        return None
    prefix, private = base / "pi", base / "pi-npm"
    made = run("the real Pi: install", npm, "install", "--global", "--prefix", str(prefix), "--ignore-scripts", "--no-audit", "--no-fund", PI,
               npm_config_cache=str(private / "cache"), npm_config_userconfig=str(private / "npmrc"), npm_config_update_notifier="false")[0]
    if not made:
        return None
    where = prefix if WINDOWS else prefix / "bin"
    return f"{where}{os.pathsep}{path}"


def bring_search(base: Path, path: str, fetch=None) -> tuple[str, str]:
    """(the new PATH, what went wrong or ""). A download that is not exactly the known file is not unpacked."""
    folder = base / "search"
    folder.mkdir(exist_ok=True)
    for name, (address, sha) in SEARCH.items():
        if shutil.which(name, path=path):
            continue
        try:
            data = fetch(address) if fetch else urllib.request.urlopen(address, timeout=60).read()
            if hashlib.sha256(data).hexdigest() != sha:
                return path, f"{name}: the download is not the known file"
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                (folder / name).write_bytes(z.read(next(n for n in z.namelist() if n.endswith("/" + name))))
        except (OSError, zipfile.BadZipFile, StopIteration) as e:
            return path, f"{name}: {e}"
    return f"{folder}{os.pathsep}{path}", ""


def kit_xml(data: bytes, *temps) -> bytes:
    """sandbox.xml as bytes that still parse, cleaned with the rules of dev/evidence.py."""
    evidence = runpy.run_path(str(HERE / "src" / "dev" / "evidence.py"))
    return evidence["clean_xml"](data, [(re.compile(pattern, flags), replacement) for pattern, flags, replacement in rules_for(*temps)])


def command(argv, env: dict, cwd, timeout: float) -> tuple[int, str]:
    """(exit code, everything it printed). At the time limit it ends with its children, and what it printed until then stays; -1 when there is no exit code."""
    try:
        p = subprocess.Popen([str(x) for x in argv], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd, start_new_session=not WINDOWS)
    except OSError as e:
        return -1, str(e)
    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out + err
    except subprocess.TimeoutExpired:
        own.stop(p)
        try:
            out, err = p.communicate(timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            out = err = ""
        return -1, f"{out}{err}\n[ended at the limit of {timeout:g} s]"
    except BaseException:
        own.stop(p)
        raise


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if "--at-desktop" in sys.argv[1:]:
        rest = [x for x in sys.argv[1:] if x != "--at-desktop"]
        if not WINDOWS:
            print("--at-desktop is for Windows; run the kit at the desktop of this computer"); return 3
        for i, arg in enumerate(rest):
            if arg == "--out" and i + 1 < len(rest):
                rest[i + 1] = str(Path(rest[i + 1]).resolve())
            elif arg.startswith("--out="):
                rest[i] = "--out=" + str(Path(arg.split("=", 1)[1]).resolve())
        if not any(x.partition("=")[0] == "--out" for x in rest):
            rest += ["--out", str(Path.cwd())]               # the task starts in another folder
        return runpy.run_path(str(HERE / "windows" / "at_desktop.py"))["outer"](HERE, rest)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path.cwd()); ap.add_argument("--wheels", type=Path); ap.add_argument("--with-pi", action="store_true"); ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if sys.version_info < (3, 12):
        print("Python 3.12 or later is needed"); return 3
    wheel = next(iter(sorted(HERE.glob("dist/atlas_core-*.whl"))), None)
    old = next(iter(sorted(HERE.glob("dist/previous/atlas_core-*.whl"))), None)
    if not wheel:
        print("this folder has no dist/atlas_core-*.whl; unpack the whole kit"); return 3
    if a.with_pi:
        print("about 20 minutes; please leave this window open", flush=True)
    base = Path(tempfile.mkdtemp(prefix="atlas-check-")).resolve()
    try:
        env = own.private_env(os.environ, base)
        (base / "user").mkdir()
    except BaseException:
        own.discard(base)
        raise
    uv = shutil.which("uv")

    def run(label, *argv, ok=(0,), timeout=600, cwd=None, **more):
        t = time.monotonic()
        code, text = command(argv, {**env, **{k: str(v) for k, v in more.items()}}, cwd or base, timeout)
        logs[label] = f"$ {' '.join(map(str, argv))}\n{text}\n[exit {code}, {time.monotonic() - t:.1f} s]\n"
        return code in ok, code, text

    def python(venv): return venv / SCRIPTS / f"python{EXE}"

    def environment(name, *packages):
        venv = base / name
        made = run(f"{name}: environment", uv, "venv", "--python", sys.executable, venv)[0] if uv else run(f"{name}: environment", sys.executable, "-m", "venv", venv)[0]
        offline = ["--no-index", "--find-links", a.wheels.resolve()] if a.wheels else []
        installer = [uv, "pip", "install", "--python", python(venv)] if uv else [python(venv), "-m", "pip", "install", "--disable-pip-version-check"]
        return venv, made and run(f"{name}: install", *installer, *offline, "--constraint", HERE / "constraints.txt", *packages)[0]

    def atlas(venv, home, *args, label=None, **k):
        return run(label or f"atlas {' '.join(map(str, args))}", venv / SCRIPTS / f"atlas{EXE}", "--home", home, *args, **k)

    before = {p: p.stat().st_mtime_ns for p in (Path.home() / ".atlas", Path.home() / ".atlas" / "config") if p.exists()}
    profiles_before = own.profiles()
    try:
        session: dict = {}
        if SYSTEM == "windows":
            try:
                session = desktop_session()
            except OSError as e:
                session = {"error": e}
        if (got := seat(SYSTEM, session)) is not None:
            report("a session with a desktop", got[0], got[1], core=False)
        if SYSTEM == "windows":
            high = admin(SYSTEM)
            report("an ordinary account, not an administrator", "BLOCKED" if high else "PASSED", "started as administrator; the check means more without" if high else "", core=False)
        report("this system", "PASSED", f"{SYSTEM}, {platform.machine()}, {platform.release()}, Python {platform.python_version()}" + (", with uv" if uv else ", with pip"))
        venv, installed = environment("current", wheel, "pytest==8.4.2")
        if not report("install the package", "PASSED" if installed else "BLOCKED", "" if installed else "see the log; downloading needs a network, or use --wheels"):
            return finish(a, base, before, profiles_before)
        version = wheel.name.split("-")[1]
        home = base / "home ä 日本"
        _, _, text = atlas(venv, home, "version")
        report("the program starts and knows its version", "PASSED" if version in text else "FAILED", version)
        ok, _, text = run("portable tests", python(venv), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs", HERE / "tests" / "portable")
        report("portable tests", "PASSED" if ok else "FAILED", (text.strip().splitlines() or ["no output"])[-1].strip("= "))
        ok, _, text = atlas(venv, home, "setup", "--verify", ok=(0, 4))
        report("atlas setup --verify", "PASSED" if ok else "FAILED", (text.strip().splitlines() or ["no output"])[-1])
        atlas(venv, home, "init")
        ok, code, text = run("doctor", venv / SCRIPTS / f"atlas{EXE}", "--home", home, "--json", "doctor", "--system", ok=(0, 4))
        try:
            state = {r["check"]: r for r in json.loads(text[text.index("["):text.rindex("]") + 1])}
        except ValueError:
            state = {}
        box = state.get("sandbox", {})
        honest = {"macos": box.get("state") == "ok", "linux": box.get("state") in ("ok", "info"), "windows": box.get("state") in ("ok", "info", "warn")}[SYSTEM]
        report("the sandbox state is told honestly", "PASSED" if honest else "FAILED", str(box.get("detail", "no answer"))[:200])
        if SYSTEM == "macos":
            report("a sandbox for workers", "PASSED" if honest else "BLOCKED", "present; no worker is started by this check", core=False)
        else:
            report("a sandbox for workers", "PASSED" if box.get("state") == "ok" else "BLOCKED", "present; no worker is started by this check" if box.get("state") == "ok" else str(box.get("detail", "no answer"))[:200], core=False)
        if (HERE / "src").is_dir():
            wanted = tomllib.loads((HERE / "src" / "dev" / "sandbox-tests.toml").read_text(encoding="utf-8"))
            ids, real_pi = required(SYSTEM, wanted)
            gate = runpy.run_path(str(HERE / "src" / "dev" / "sandbox_gate.py"))
            brought = None
            if real_pi and not shutil.which("pi") and a.with_pi:
                brought = bring_pi(run, base, env["PATH"])
            way = brought or env["PATH"]
            if WINDOWS and a.with_pi and real_pi:
                way, wrong = bring_search(base, way)
                logs["the search programs"] = wrong or "there"
            pi = bool(real_pi) and (shutil.which("pi") is not None or brought is not None)
            files = sorted({i.partition("::")[0] for i in ids} | ({"tests/test_real_pi.py"} if pi else set()))
            found, problems, xml = {}, [], base / "sandbox.xml"
            if files:
                run("sandbox tests", python(venv), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs", *files, "--junitxml", xml, ok=(), cwd=HERE / "src", timeout=3600, ATLAS_VM="1", PYTHONPATH=HERE / "src" / "core", **({"ATLAS_REAL_PI": "1"} if pi else {}), PATH=way)
                if xml.is_file():
                    found = gate["states"](gate["ElementTree"].parse(xml).getroot())
                    problems = gate["verdict"](found, wanted[SYSTEM])
            (base / "sandbox.json").write_text(json.dumps({"system": SYSTEM, "states": found, "problems": problems}, indent=1, sort_keys=True), encoding="utf-8")
            report("the sandbox keeps what it must: files, network, processes, workers, checks, schedules", *judge([p for p in problems if "test_real_pi" not in p], found, ids), core=False)
            if pi:
                report("the real Pi works in the sandbox (stand-in model)", *judge(problems, found, real_pi), core=False)
            elif shutil.which("node") is None:
                report("the real Pi works in the sandbox (stand-in model)", "BLOCKED", "Node.js is not installed; the rest was checked", core=False)
            else:
                report("the real Pi works in the sandbox (stand-in model)", "BLOCKED", f"Pi is not installed; npm install -g {PI}", core=False)

            if WINDOWS:          # some tests kill a run on purpose; the next run would remove its empty profile, and here there is none
                run("remove the profiles of killed runs", python(venv), "-c", "from atlas_core import cage; cage.tidy()")

        # a damaged installation must say so, and installing again must put it right
        site = Path(run("where", python(venv), "-c", "import croniter, pathlib; print(pathlib.Path(croniter.__file__).parent)")[2].strip())
        if site.is_dir():
            site.rename(site.with_name("croniter-away"))
            _, code, text = atlas(venv, home, "schedule", "list", label="missing dependency", ok=())
            report("a missing package is explained", "PASSED" if code not in (0, -1) and "croniter" in text and "Traceback" not in text else "FAILED")
            site.with_name("croniter-away").rename(site)

        if old:
            other, ok = environment("previous", old)
            h = base / "home from before"
            if ok and atlas(other, h, "init", label="previous: init")[0]:
                atlas(other, h, "starter", "add", "code-reviewer", "--yes", label="previous: add an agent")
                marks = fingerprint(h)
                up = atlas(venv, h, "agents", "load", "code-reviewer", label="upgrade: load the agent")[0] and atlas(venv, h, "doctor", label="upgrade: doctor", ok=(0, 4))[0]
                kept = all(fingerprint(h).get(k) == v for k, v in marks.items() if k.startswith(("agents", "config", "skills")))
                report("a home of the previous version works, and its content is not rewritten", "PASSED" if up and kept else "FAILED", old.name.split("-")[1])
                report("going back to the previous version works", "PASSED" if atlas(other, h, "agents", "load", "code-reviewer", label="rollback: load the agent")[0] else "FAILED")
            else:
                why = "it only knew macOS" if SYSTEM != "macos" else "see the log"
                report("upgrade from the previous version", "FAILED" if SYSTEM == "macos" else "BLOCKED", why, core=SYSTEM == "macos")
        tried = False
        for tool, argv, place in (("uv tool", [uv, "tool", "install", "--python", sys.executable, "--constraints", HERE / "constraints.txt", wheel], {"UV_TOOL_DIR": base / "uvt", "UV_TOOL_BIN_DIR": base / "uvb"}),
                                  ("pipx", [shutil.which("pipx"), "install", "--python", sys.executable, wheel], {"PIPX_HOME": base / "pxt", "PIPX_BIN_DIR": base / "pxb", "PIPX_MAN_DIR": base / "pxm"})):
            if a.wheels:
                report(f"install with {tool}", "BLOCKED", "needs a network", core=False)
                continue
            if not argv[0]:
                continue
            tried = True
            out = base / ("uvb" if tool == "uv tool" else "pxb")
            ok = run(f"{tool}: install", *argv, **place)[0] and version in run(f"{tool}: version", out / f"atlas{EXE}", "version")[2]
            gone = run(f"{tool}: uninstall", argv[0], *(["tool"] if tool == "uv tool" else []), "uninstall", "atlas-core", **place)[0] and not (out / f"atlas{EXE}").exists()
            report(f"install and uninstall with {tool}", "PASSED" if ok and gone else "FAILED", core=False)
        if not tried and not a.wheels:
            report("install with uv tool or pipx", "BLOCKED", "neither uv nor pipx is installed", core=False)
        remover = [uv, "pip", "uninstall", "--python", python(venv), "atlas-core"] if uv else [python(venv), "-m", "pip", "uninstall", "-y", "atlas-core"]
        ok = run("uninstall", *remover)[0]
        report("uninstalling removes the program and keeps the home", "PASSED" if ok and not (venv / SCRIPTS / f"atlas{EXE}").exists() and (home / "atlas-home.json").is_file() else "FAILED")
        return finish(a, base, before, profiles_before)
    except KeyboardInterrupt:
        report("finished", "BLOCKED", "stopped by a person")
        return finish(a, base, before, profiles_before)
    except BaseException:
        own.discard(base)
        raise


def fingerprint(home: Path) -> dict:
    return {f.relative_to(home).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in home.rglob("*") if f.is_file() and not f.is_symlink()}


def finish(a, base: Path, before: dict, profiles_before: set[str] | None = None) -> int:
    """Ends the check: takes what base holds into memory first, ends and names what is left of it, then writes the archive."""
    left: list[str] = []
    extra: dict[str, bytes] = {}
    if (base / "sandbox.json").is_file():
        text = clean((base / "sandbox.json").read_text(encoding="utf-8"), base, HERE)
        try:
            json.loads(text)
            extra["sandbox.json"] = text.encode("utf-8")
        except ValueError:
            left.append("sandbox.json")
    if (base / "sandbox.xml").is_file() and (HERE / "src" / "dev" / "evidence.py").is_file():
        try:
            extra["sandbox.xml"] = kit_xml((base / "sandbox.xml").read_bytes(), base, HERE)
        except Exception:
            left.append("sandbox.xml")
    ended, seen, unseen = [], [], ""
    try:
        for pid, text in own.own_processes(base):
            if own.runs_from(base, text):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGTERM)
                ended.append(pid)
            else:
                seen.append(pid)                            # it only names the folder, as an editor or `tail` of a person would: not ours to end
    except OSError as e:
        unseen = str(e)
    fresh = own.profiles() - (profiles_before or set())
    if a.keep:
        report("the check left nothing behind", "PASSED", "kept on request: the folder")
    else:
        why = []
        left_behind = not own.discard(base)
        if ended:
            why.append("ended the processes " + ", ".join(map(str, ended)))
        if seen:
            why.append("still at work with the folder, not ended: " + ", ".join(map(str, seen)))
        if fresh:
            why.append("profiles that were not there before: " + ", ".join(sorted(fresh)))
        if left_behind:
            print(f"left behind: {base}", flush=True)
            why.append(f"left behind: {base}")
        report("the check left nothing behind", "FAILED" if why else "BLOCKED" if unseen else "PASSED", "; ".join([*why, unseen]).strip("; "))
    after = {p: p.stat().st_mtime_ns for p in before if p.exists()}
    report("your own ~/.atlas was left alone", "PASSED" if after == before else "FAILED", "" if after == before else "it changed during the check; another Atlas may be running")
    states = {r["state"] for r in rows}
    result, code = ("FAILED", 1) if "FAILED" in states else ("BLOCKED", 3) if any(r["state"] == "BLOCKED" and r["core"] for r in rows) else ("PASSED", 0)
    summary = {"schema": "atlas-verification/1", "result": result, "system": SYSTEM, "release": platform.release(), "machine": platform.machine(), "python": platform.python_version(),
               "evidence": "native run on this system", "package": next(iter((HERE / "dist").glob("*.whl"))).name, "checks": rows}
    summary["package_sha256"] = hashlib.sha256((HERE / "dist" / summary["package"]).read_bytes()).hexdigest()
    if left:
        summary["left_out"] = left
    a.out.mkdir(parents=True, exist_ok=True)
    archive = a.out / f"atlas-evidence-{SYSTEM}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.zip"
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as z:          # "x": never over a file that is there
        z.writestr("log.txt", clean("\n".join(f"===== {k}\n{v}" for k, v in logs.items()), base, HERE))
        for name, data in extra.items():
            z.writestr(name, data)
        text = clean(json.dumps(summary, indent=2, ensure_ascii=False), base, HERE)
        try:
            json.loads(text)
        except ValueError:
            left.append("result.json")
            text = json.dumps({"schema": "atlas-verification/1", "result": result, "left_out": sorted(set(left))})
        z.writestr("result.json", text)
    print(f"\n{result}: {sum(r['state'] == 'PASSED' for r in rows)} passed, {sum(r['state'] == 'FAILED' for r in rows)} failed, {sum(r['state'] == 'BLOCKED' for r in rows)} blocked\nevidence: {archive}")
    return code


if __name__ == "__main__":
    sys.exit(main())
