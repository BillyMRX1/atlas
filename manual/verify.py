#!/usr/bin/env python3
"""Checks this Atlas package on this computer and leaves one evidence archive. Standard library only; Python 3.12 or later.

Everything happens in a new temporary folder: its own Python environment, Atlas home and user folder. It installs nothing for the
computer or your account, needs no administrator, registers no service, starts no model and does not read your ~/.atlas.
It also tries the sandbox of this system with harmless files of its own.
Python packages are downloaded from PyPI unless --wheels names a folder that has them.

PASSED   checked here, and right          FAILED   checked here, and wrong          BLOCKED  could not be checked here
Exit code: 0 the core checks passed; 1 something failed; 3 nothing failed, but a core check was blocked.
usage: verify.py [--out FOLDER] [--wheels FOLDER] [--keep]"""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WINDOWS = sys.platform == "win32"
SYSTEM = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
SCRIPTS, EXE = ("Scripts", ".exe") if WINDOWS else ("bin", "")
rows, logs = [], {}
TRIALS = {"macos": (), "linux": ("test_bubble.py", "test_linux_state.py", "test_only_run.py"), "windows": ("test_cage.py",)}


def clean(text: str, *temps) -> str:
    """Nothing personal leaves this computer: no user name, no computer name, no home path."""
    for t in temps:
        for form in {str(t), str(t).replace("\\", "\\\\"), Path(t).as_posix()}:
            text = text.replace(form, "<TEMP>")
    home = str(Path.home())
    for form in {home, home.replace("\\", "\\\\"), Path(home).as_posix()}:
        text = text.replace(form, "<HOME>")
    for private in {Path.home().name, os.environ.get("USERNAME", ""), os.environ.get("USER", ""), platform.node(), platform.node().split(".")[0]}:
        if len(private) > 2:
            text = re.sub(re.escape(private), "<PRIVATE>", text, flags=re.IGNORECASE)
    return text


def report(name, state, detail="", core=True):
    rows.append({"check": name, "state": state, "core": core, "detail": detail})
    print(f"{state:<8} {name}" + (f": {detail}" if detail else ""), flush=True)
    return state == "PASSED"


def trial(code: int, text: str) -> tuple[str, str]:
    """The state and a detail of one pytest run: only a trial that ran completely counts as passed."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    line = lines[-1] if lines else ""
    if code not in (0, 5):
        return "FAILED", line or "no output"
    found = re.search(r"(\d+) passed", line)
    if found and int(found.group(1)) > 0 and "skipped" not in line:
        return "PASSED", line
    return "BLOCKED", f"not everything could be tried here: {line}" if line else "no output"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path.cwd()); ap.add_argument("--wheels", type=Path); ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if sys.version_info < (3, 12):
        print("Python 3.12 or later is needed"); return 3
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    wheel = next(iter(sorted(HERE.glob("dist/atlas_core-*.whl"))), None)
    old = next(iter(sorted(HERE.glob("dist/previous/atlas_core-*.whl"))), None)
    if not wheel:
        print("this folder has no dist/atlas_core-*.whl; unpack the whole kit"); return 3
    base = Path(tempfile.mkdtemp(prefix="atlas-check-")).resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ATLAS_", "PYTHON", "UV_", "PIP_", "VIRTUAL_ENV"))}
    env |= {"ATLAS_TARGET_HOME": str(base / "user"), "ATLAS_COORDINATION_DIR": str(base / "coordination"), "PYTHONDONTWRITEBYTECODE": "1"}
    (base / "user").mkdir()
    uv = shutil.which("uv")

    def run(label, *argv, ok=(0,), timeout=600, **more):
        t = time.monotonic()
        try:
            r = subprocess.run([str(x) for x in argv], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env={**env, **{k: str(v) for k, v in more.items()}}, cwd=base)
            text, code = r.stdout + r.stderr, r.returncode
        except (OSError, subprocess.TimeoutExpired) as e:
            text, code = str(e), -1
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
    try:
        report("this system", "PASSED", f"{SYSTEM}, {platform.machine()}, {platform.release()}, Python {platform.python_version()}" + (", with uv" if uv else ", with pip"))
        venv, installed = environment("current", wheel, "pytest==8.4.2")
        if not report("install the package", "PASSED" if installed else "BLOCKED", "" if installed else "see the log; downloading needs a network, or use --wheels"):
            return finish(a, base, before)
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
        honest = {"macos": box.get("state") == "ok", "linux": box.get("state") in ("ok", "info"), "windows": box.get("state") not in (None, "ok")}[SYSTEM]
        report("the sandbox state is told honestly", "PASSED" if honest else "FAILED", str(box.get("detail", "no answer"))[:200])
        if SYSTEM == "macos":
            report("a sandbox for workers", "PASSED" if honest else "BLOCKED", "present; no worker is started by this check", core=False)
        elif SYSTEM == "linux":
            report("a sandbox for workers", "PASSED" if box.get("state") == "ok" else "BLOCKED", "present; no worker is started by this check" if box.get("state") == "ok" else str(box.get("detail", "no answer"))[:200], core=False)
        else:
            report("a sandbox for workers", "BLOCKED", "Atlas has no sandbox for this system yet, and refuses workers", core=False)
        if TRIALS[SYSTEM]:
            _, code, text = run("sandbox trial", python(venv), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs", "-k", "real or control or refusal or other_rights", *[HERE / "tests" / "sandbox" / name for name in TRIALS[SYSTEM]], ok=(0,), ATLAS_VM="1")
            report("the sandbox closes everything it must (real trial)", *trial(code, text), core=False)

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
        for tool, argv, place in (("uv tool", [uv, "tool", "install", "--python", sys.executable, "--constraints", HERE / "constraints.txt", wheel], {"UV_TOOL_DIR": base / "uvt", "UV_TOOL_BIN_DIR": base / "uvb"}),
                                  ("pipx", [shutil.which("pipx"), "install", "--python", sys.executable, wheel], {"PIPX_HOME": base / "pxt", "PIPX_BIN_DIR": base / "pxb", "PIPX_MAN_DIR": base / "pxm"})):
            if not argv[0] or a.wheels:
                report(f"install with {tool}", "BLOCKED", f"{tool.split()[0]} is not installed" if not argv[0] else "needs a network", core=False)
                continue
            out = base / ("uvb" if tool == "uv tool" else "pxb")
            ok = run(f"{tool}: install", *argv, **place)[0] and version in run(f"{tool}: version", out / f"atlas{EXE}", "version")[2]
            gone = run(f"{tool}: uninstall", argv[0], *(["tool"] if tool == "uv tool" else []), "uninstall", "atlas-core", **place)[0] and not (out / f"atlas{EXE}").exists()
            report(f"install and uninstall with {tool}", "PASSED" if ok and gone else "FAILED", core=False)
        remover = [uv, "pip", "uninstall", "--python", python(venv), "atlas-core"] if uv else [python(venv), "-m", "pip", "uninstall", "-y", "atlas-core"]
        ok = run("uninstall", *remover)[0]
        report("uninstalling removes the program and keeps the home", "PASSED" if ok and not (venv / SCRIPTS / f"atlas{EXE}").exists() and (home / "atlas-home.json").is_file() else "FAILED")
        return finish(a, base, before)
    except KeyboardInterrupt:
        report("finished", "BLOCKED", "stopped by a person")
        return finish(a, base, before)


def fingerprint(home: Path) -> dict:
    return {f.relative_to(home).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in home.rglob("*") if f.is_file() and not f.is_symlink()}


def finish(a, base: Path, before: dict) -> int:
    after = {p: p.stat().st_mtime_ns for p in before if p.exists()}
    report("your own ~/.atlas was left alone", "PASSED" if after == before else "FAILED", "" if after == before else "it changed during the check; another Atlas may be running")
    states = {r["state"] for r in rows}
    result, code = ("FAILED", 1) if "FAILED" in states else ("BLOCKED", 3) if any(r["state"] == "BLOCKED" and r["core"] for r in rows) else ("PASSED", 0)
    summary = {"schema": "atlas-verification/1", "result": result, "system": SYSTEM, "release": platform.release(), "machine": platform.machine(), "python": platform.python_version(),
               "evidence": "native run on this system", "package": next(iter((HERE / "dist").glob("*.whl"))).name, "checks": rows}
    summary["package_sha256"] = hashlib.sha256((HERE / "dist" / summary["package"]).read_bytes()).hexdigest()
    a.out.mkdir(parents=True, exist_ok=True)
    archive = a.out / f"atlas-evidence-{SYSTEM}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("result.json", clean(json.dumps(summary, indent=2, ensure_ascii=False), base, HERE))
        z.writestr("log.txt", clean("\n".join(f"===== {k}\n{v}" for k, v in logs.items()), base, HERE))
    if a.keep:
        print(f"kept: {base}")
    else:
        shutil.rmtree(base, ignore_errors=True)
    print(f"\n{result}: {sum(r['state'] == 'PASSED' for r in rows)} passed, {sum(r['state'] == 'FAILED' for r in rows)} failed, {sum(r['state'] == 'BLOCKED' for r in rows)} blocked\nevidence: {archive}")
    return code


if __name__ == "__main__":
    sys.exit(main())
