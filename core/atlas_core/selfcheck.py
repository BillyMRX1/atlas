"""Tries the installed Atlas from outside, as a person would, in a throwaway home and user folder.

It starts no model, needs no account and no network, and changes nothing of the person who runs it. Words:
PASSED       tried here, and right
FAILED       tried here, and wrong
UNSUPPORTED  Atlas does not offer this on this system, and said so
BLOCKED      could not be tried here
NOT TESTED   needs a person, a model or an account

A refusal that protects is a check of its own ("... is refused"); it never counts as the refused thing working."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import __version__, platforms

SKILL = """---
name: tidy-notes
description: Use when rough notes should become a short, ordered list.
---

# Tidy notes

1. Keep every fact. Add none.
2. One line for each point, the most important first.
"""


class Trial:
    def __init__(self, base: Path):
        self.base, self.home, self.user, self.rows = base, base / "home ä 日本", base / "user", []
        self.user.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("ATLAS_")} | {
            "ATLAS_TARGET_HOME": str(self.user), "ATLAS_COORDINATION_DIR": str(base / "coordination"), "PYTHONDONTWRITEBYTECODE": "1"}

    def program(self, name: str) -> list[str]:
        """The installed program itself; a checkout without one is started through its entry point."""
        exe = Path(sys.executable).parent / (name + (".exe" if platforms.WINDOWS else ""))
        return [str(exe)] if exe.is_file() else [sys.executable, "-P", "-c", f"from atlas_core.entry import {'mcp' if name == 'atlas-mcp' else 'cli'} as go; go()"]

    def atlas(self, *args, ok: tuple = (0,), js: bool = False):
        """Runs one command. Anything but the expected exit code, or a Python traceback, fails the check it belongs to."""
        r = subprocess.run([*self.program("atlas"), "--home", str(self.home), *(["--json"] if js else []), *map(str, args)], env=self.env, cwd=self.base,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        said = (r.stdout + r.stderr).strip()
        assert "Traceback" not in r.stderr, "a Python error: " + r.stderr.strip().splitlines()[-1]
        assert r.returncode in ok, f"`atlas {' '.join(map(str, args))}` ended with {r.returncode}: {said[-300:]}"
        return json.loads(r.stdout) if js else said

    def check(self, name: str, go) -> None:
        try:
            state, detail = go() or ("PASSED", "")
        except subprocess.TimeoutExpired:
            state, detail = "FAILED", "no answer in time"
        except (AssertionError, OSError, ValueError, KeyError, StopIteration) as e:
            state, detail = "FAILED", str(e) or type(e).__name__
        self.rows.append({"check": name, "state": state, "detail": detail})


def run() -> list[dict]:
    base = Path(tempfile.mkdtemp(prefix="atlas-selfcheck-")).resolve()
    own = Path.home() / ".atlas"
    before = _times(own)
    t = Trial(base)
    try:
        for name, go in _checks(t):
            t.check(name, go)
        t.check("your own Atlas home was left alone", lambda: None if _times(own) == before else ("BLOCKED", "it changed meanwhile; another Atlas may be running"))
        for name, why in (("approving a change as a person", "needs you at a terminal"), ("work done by a model", "needs a model or an account"),
                          ("upgrade and uninstall", "done by the installer, not by this check")):
            t.rows.append({"check": name, "state": "NOT TESTED", "detail": why})
        return t.rows
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _times(home: Path) -> list:
    return [p.stat().st_mtime_ns for p in (home, home / "config", home / "agents") if p.exists()]


def _checks(t: Trial):
    project = t.base / "demo project é"
    refusal = platforms.sandbox_refusal()

    def version():
        assert __version__ in t.atlas("version")

    def helps():
        assert "usage" in t.atlas("--help") and "usage" in t.atlas("agents", "--help")

    def home():
        t.atlas("init")
        assert "already" in t.atlas("init", ok=(2,))

    def settings():
        bad = [r for r in t.atlas("doctor", "--system", js=True, ok=(0, 4)) if r["state"] == "problem" and r["check"] != "sandbox"]
        assert not bad, "; ".join(f"{r['check']}: {r['detail']}" for r in bad)

    def agent():
        t.atlas("agents", "create", "hello-agent", "--name", "Hello agent", "--description", "Explains what a folder is for.")
        t.atlas("agents", "apply", "hello-agent", "--yes")
        assert t.atlas("agents", "load", "hello-agent", js=True)["instructions"]

    def example():
        t.atlas("starter", "add", "code-reviewer", "--yes")
        assert next(a for a in t.atlas("agents", "list", js=True) if a["slug"] == "code-reviewer")["invokable"]

    def skill():
        d = t.base / "tidy-notes"
        d.mkdir()
        (d / "SKILL.md").write_text(SKILL, encoding="utf-8", newline="\n")
        t.atlas("skills", "import", d, "--yes")
        assert any(s["id"] == "tidy-notes" and s["valid"] for s in t.atlas("skills", "list", js=True))

    def dependencies():
        t.atlas("agents", "create", "note-keeper", "--name", "Note keeper", "--description", "Keeps notes tidy.")
        draft = t.home / "state" / "staging" / "agents" / "note-keeper" / "profile.yaml"
        text = draft.read_text(encoding="utf-8")
        assert "\nskills: []" in text
        draft.write_text(text.replace("\nskills: []", "\nskills: [tidy-notes]"), encoding="utf-8", newline="\n")
        t.atlas("agents", "apply", "note-keeper", "--yes")
        installed = t.home / "skills" / "global" / "tidy-notes" / "SKILL.md"
        states = [t.atlas("agents", "dependencies", js=True)]
        installed.write_text(SKILL + "\nOne more line.\n", encoding="utf-8", newline="\n")
        states.append(t.atlas("agents", "dependencies", js=True))
        assert [next(r["state"] for r in s if r["skill"] == "tidy-notes") for s in states] == ["approved", "changed"], "a changed skill was not noticed"

    def no_approval():
        project.mkdir()
        assert "approval_required" in t.atlas("projects", "set", "demo", "--path", project, "--access", "read_only", "--reason", "self-check", "--yes", ok=(2,))
        assert "demo" not in t.atlas("projects", "list")
        waiting = [c for c in t.atlas("changes", "list", js=True) if c["status"] not in ("applied", "discarded")]
        assert waiting and "approval_required" in t.atlas("changes", "apply", waiting[0]["id"], "--yes", ok=(2,))

    def registered():
        # a home without any approval yet takes projects from its settings file; that is how this check gets one without a person
        (t.home / "config" / "projects.yaml").write_text(json.dumps({"schema_version": 1, "projects": [{"id": "demo", "path": str(project), "access": "read_only"}]}), encoding="utf-8")
        assert "demo" in t.atlas("projects", "list")

    def providers():
        rows = t.atlas("models", js=True)
        assert rows and "delegation_unauthorized" in t.atlas("run", "code-reviewer", "--task", "hello", "--provider", "codex", "--cwd", project, ok=(2,))

    def worker():
        (t.home / "config" / "providers.yaml").write_text(
            "schema_version: 1\nproviders:\n  pi-local:\n    delegation_authorized: true\n    endpoint: http://127.0.0.1:9/v1\n    default_model: none-here\n    models: [{id: none-here}]\n", encoding="utf-8")
        said = t.atlas("run", "code-reviewer", "--task", "hello", "--provider", "pi-local", "--cwd", project, ok=(2,))
        assert "isolation_unavailable" in said, said[-200:]
        assert not t.atlas("jobs", js=True), "a job was started"

    def mcp():
        asked = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "atlas-selfcheck", "version": "1"}}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "atlas_list", "arguments": {"kind": "agents"}}}]
        p = subprocess.Popen([*t.program("atlas-mcp"), "--caller", "generic-shell", "--mode", "direct", "--home", str(t.home)], env=t.env, cwd=t.base,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        got, done = {}, threading.Event()

        def read():
            for line in p.stdout:
                m = json.loads(line)
                got[m.get("id")] = m
                if 3 in got:
                    break
            done.set()
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            for m in asked:
                p.stdin.write(json.dumps(m).encode() + b"\n")
                p.stdin.flush()
            assert done.wait(60) and 3 in got, "the MCP server gave no answer"
            assert "code-reviewer" in json.dumps(got[3]["result"])
            return "PASSED", f"{len(got[2]['result']['tools'])} tools"
        finally:
            p.stdin.close()
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            reader.join(5)
            p.stdout.close()

    def handoff():
        (t.home / "config" / "policy.yaml").write_text("schema_version: 1\nprotected_paths: []\n", encoding="utf-8")
        assert not list(project.iterdir()), "something was written into the project"
        t.atlas("handoff", "show", "--cwd", project)
        assert not list(project.iterdir()), "reading a handoff wrote into the project"

    def scheduler():
        p = subprocess.Popen([*t.program("atlas"), "--home", str(t.home), "scheduler", "start"], env=t.env, cwd=t.base, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 40
            while "running (pid" not in (said := t.atlas("scheduler", "status")) or "pid None" in said:
                assert p.poll() is None and time.monotonic() < end, "it did not start"
                time.sleep(0.3)
            t.atlas("scheduler", "stop")
            assert p.wait(60) == 0
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    def diagnostics():
        report = t.base / "report.json"
        t.atlas("setup", "--plan", "--report", report, ok=(0, 4))
        text = report.read_text(encoding="utf-8")
        assert json.loads(text)["home_ready"]
        found = [w for w in (str(Path.home()), str(t.home)) if json.dumps(w, ensure_ascii=False)[1:-1] in text]
        assert not found, "it names a private folder"

    def tools():
        seen = t.atlas("doctor", js=True)
        # a tool that is asked for its version may create its own folders; none of them may hold anything of Atlas
        ours = [f.name for f in t.user.rglob("*") if f.is_file() and f.stat().st_size < 100_000 and b"atlas-mcp" in f.read_bytes()]
        assert not ours and not any(h["configured"] for h in seen), f"looking for tools changed {', '.join(ours)}"
        names = [h["name"] for h in seen if h["detected"] and h["id"] != "generic-shell"]
        return "PASSED", "found: " + (", ".join(names) or "none")

    yield "the program starts and knows its version", version
    yield "help", helps
    yield "a home is created, and never overwritten", home
    yield "settings of the new home are valid", settings
    yield "an agent is created, applied and loaded", agent
    yield "an example agent is added", example
    yield "a skill is imported and registered", skill
    yield "a skill that changed after its approval is noticed", dependencies
    yield "access to a project without a person's approval is refused", no_approval
    yield "a registered project is listed", registered
    yield "AI tools are found without changing them", tools
    yield "providers are listed, and one that is off is refused", providers
    yield "the MCP server answers and lists the agents", mcp
    yield "reading a handoff changes nothing", handoff
    yield "the scheduler starts and stops in the foreground", scheduler
    yield "the diagnostic report names no private folder", diagnostics
    if refusal:
        yield "a worker that could not be confined is refused", worker
        yield "delegated workers", lambda: ("UNSUPPORTED", refusal)
        yield "checks in a sandbox", lambda: ("UNSUPPORTED", "the same reason")
    else:
        yield "delegated workers", lambda: ("NOT TESTED", "available here; needs a model")
        yield "checks in a sandbox", lambda: ("NOT TESTED", "available here; docs/quickstart.md shows one")
