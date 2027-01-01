#!/usr/bin/env python3
"""Builds one verification kit per system from COMMITTED files. usage: make_kits.py OUT_FOLDER [--previous WHEEL] [--online]"""
import argparse
import hashlib
import subprocess
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("out", type=Path); ap.add_argument("--previous", type=Path); ap.add_argument("--online", action="store_true", help="may download the build tool")
a = ap.parse_args()
offline = [] if a.online else ["--offline"]
a.out.mkdir(parents=True, exist_ok=True)
if subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True, text=True, check=True).stdout.strip():
    raise SystemExit("commit first: a kit is made from committed files only")
with tempfile.TemporaryDirectory() as t:
    tree = Path(t, "src")
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", REPO, tree], check=True)
    subprocess.run(["uv", "build", "-q", *offline, "--out-dir", a.out.resolve()], cwd=tree, check=True)
    subprocess.run(["uv", "export", "-q", *offline, "--frozen", "--no-header", "--no-hashes", "--no-emit-project", "--all-groups", "-o", Path(t, "constraints.txt")], cwd=tree, check=True, stdout=subprocess.DEVNULL)
    version = next(l.split('"')[1] for l in (tree / "pyproject.toml").read_text(encoding="utf-8").splitlines() if l.startswith("version"))
    wheel = a.out / f"atlas_core-{version}-py3-none-any.whl"
    folders = ("core", "sandbox", "schemas", "defaults", "templates", "integrations", "providers", "skills", "starter", "gui", "bin", "dev", "tests", "examples")
    listed = [n for n in subprocess.run(["git", "ls-files", "--", *folders, "pyproject.toml", "README.md"], cwd=tree, capture_output=True, text=True, check=True).stdout.splitlines() if n]
    for system in ("macos", "linux", "windows"):
        top, kit = f"atlas-verify-{system}", a.out / f"atlas-verify-{system}-{version}.zip"
        with zipfile.ZipFile(kit, "w", zipfile.ZIP_DEFLATED) as z:
            def put(f: Path, name: str):
                data = f.read_bytes()
                if Path(name).suffix in (".cmd", ".txt"):
                    data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                info = zipfile.ZipInfo(f"{top}/{name}", (2026, 1, 1, 0, 0, 0))
                info.external_attr = (0o755 if f.suffix in (".sh", ".py", ".cjs") else 0o644) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, data)
            put(wheel, f"dist/{wheel.name}")
            put(Path(t, "constraints.txt"), "constraints.txt")
            if a.previous:
                put(a.previous, f"dist/previous/{a.previous.name}")
            for name in ("verify.py", "own.py"):
                put(tree / "manual" / name, name)
            at_top = ("START-HERE.cmd", "READ-ME-FIRST.txt") if system == "windows" else ()
            for name in at_top:
                put(tree / "manual" / system / name, name)
            for f in sorted((tree / "manual" / system).iterdir()):
                if f.name not in at_top:
                    put(f, f"{system}/{f.name}")
            for folder in ("tests/portable",):
                for f in sorted((tree / folder).rglob("*")):
                    if f.is_file():
                        put(f, f.relative_to(tree).as_posix())
            if system != "macos":
                for name in listed:
                    put(tree / name, f"src/{name}")
sums = "".join(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n" for f in sorted(a.out.iterdir()) if f.suffix in (".whl", ".gz", ".zip"))
(a.out / "SHA256SUMS").write_text(sums, encoding="utf-8")
print(sums, end="")
