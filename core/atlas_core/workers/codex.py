"""OpenAI Codex as a worker: `codex exec`, inside its own kernel sandbox and without the user's MCP servers, plugins and connectors."""
from __future__ import annotations

import functools
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .. import owned
from ..errors import fail
from . import PROJECT_ONLY
from .contract import Adapter, Launch, Run, answer, json_lines

ANSWER_SECONDS = 20
NO_EXTRAS = ["-c", "features.plugins=false", "-c", "features.apps=false"]
OLDEST = (0, 169, 0)      # before this, `codex exec` could trust a project by itself and then start the servers in its .codex folder
SHARED_TEMPORARY = ("/private/tmp", "/private/var/tmp")
TOOL_FOLDERS = ("/Library/Developer", "/opt/homebrew", "/usr/local")      # compilers, git, python: programs, nothing of the user's
_DENIED = re.compile(r"operation not permitted|permission denied|\bEPERM\b|\bEACCES\b", re.I)


def version_refusal(answer: str) -> str | None:
    """Why the Codex that gives this answer to `--version` may not be a worker. A preview of the oldest version counts as older."""
    m = re.fullmatch(r"codex(?:-cli)? (\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(?:\+\S+)?", answer.strip())
    if m and ((v := tuple(map(int, m.group(1, 2, 3)))) > OLDEST or (v == OLDEST and not m[4])):
        return None
    found = f"this is {answer.strip().split()[-1][:40]}" if m else "its version could not be read"
    return (f"Codex workers need Codex {'.'.join(map(str, OLDEST))} or later, and {found}. Older versions may start MCP servers from a project's own settings. "
            "Update Codex, or use another provider. Loading agents and using Atlas from Codex still work")


@functools.lru_cache(maxsize=8)
def _version_answer(program: str, changed: int) -> str:
    """What this program file says its version is; asked again when the file changes."""
    try:
        return subprocess.run([program, "--version"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, encoding="utf-8").stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def isolation(program: str, cwd: Path, env: Mapping[str, str]) -> tuple[str, ...]:
    """Options that keep the user's MCP servers, plugins and account connectors from a Codex worker, as for the other workers.
    Codex starts servers without the worker's environment, so the Atlas gateway among them could not tell that a worker calls.
    Codex itself is asked, in the worker's folder, because servers can come from several settings files; and asked again afterwards."""
    def ask(*args: str) -> str:
        p = subprocess.Popen([program, *args], cwd=str(cwd), env=dict(env), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, encoding="utf-8")
        try:
            out, err = p.communicate(timeout=ANSWER_SECONDS)
        except subprocess.TimeoutExpired:
            owned.kill_group(p.pid, grace=0, reap=p.poll)          # with anything it started
            p.communicate()
            fail(f"Codex did not answer `{args[-1] if len(args) == 1 else 'mcp list'}` within {ANSWER_SECONDS} s, which Atlas asks before it starts a worker", "provider_unavailable")
        if p.returncode:
            raise ValueError((err.strip().splitlines() or ["no reason given"])[0][:200])
        return out

    def enabled(options: list[str]) -> list[str]:
        return [s["name"] for s in json.loads(ask(*options, "mcp", "list", "--json")) if s.get("enabled", True)]
    try:
        if why := version_refusal(ask("--version")):
            fail(why, "isolation_unavailable")
        options = NO_EXTRAS + [x for n in enabled(NO_EXTRAS) for x in ("-c", f"mcp_servers.{n}.enabled=false")]
        left = enabled(options) if len(options) > len(NO_EXTRAS) else []
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as e:
        fail(f"cannot find out which MCP servers Codex would give the worker: {e}", "isolation_unavailable")
    if left:
        fail(f"cannot keep these MCP servers of your Codex settings from the worker: {', '.join(left)}", "isolation_unavailable")
    return tuple(options)


def project_only(run: Run) -> list[str]:
    """Options that let Codex's own kernel sandbox read only the project, instead of the whole disk as with `-s`. Before each run Codex
    itself shows that they work here: a command in this sandbox must be able to start, and must be explicitly denied reading or changing a file
    outside the project (or listing shared temporary folders). `:minimal`, the system folders, would also open the shared temporary folders,
    even for writing: the job gets its own instead."""
    rules = {":minimal": "read", **dict.fromkeys(TOOL_FOLDERS, "read"), **dict.fromkeys(SHARED_TEMPORARY, "deny"), str((run.job_dir / "tmp").resolve()): "write"}
    if run.context_dir is not None:
        rules[str(Path(run.context_dir).resolve())] = "read"
    more = "".join(f",{json.dumps(d)}={json.dumps(access)}" for d, access in rules.items())
    options = ["-c", 'default_permissions="atlas"', "-c", "permissions.atlas.network.enabled=false",
               "-c", 'permissions.atlas.filesystem={":workspace_roots"={"."="%s"}%s}' % ("write" if run.write else "read", more)]
    canary_text = "a worker must not be able to read this\n"
    canary = run.job_dir / "outside.txt"
    canary.write_text(canary_text, encoding="utf-8", newline="\n")

    def probe(*command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([run.program, "sandbox", *options, "--", *command], cwd=str(run.cwd), env=dict(run.env), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=ANSWER_SECONDS, encoding="utf-8")

    def denied(*command: str) -> bool:
        r = probe(*command)
        return r.returncode != 0 and canary_text.strip() not in (r.stdout + r.stderr) and bool(_DENIED.search(r.stderr))

    try:
        held = (probe("/usr/bin/true").returncode == 0
                and denied("/bin/cat", str(canary))
                and denied("/usr/bin/touch", str(canary))
                and all(denied("/bin/ls", d) for d in SHARED_TEMPORARY))
    except (OSError, subprocess.SubprocessError):
        held = False
    if not held:
        fail("Codex could not show that its sandbox keeps a worker inside the project (`read_project_only`, `write_project_only`)", "isolation_unavailable")
    return options


class Codex(Adapter):
    omits_model = "cli omits model id"

    def refusal(self, program: str) -> str | None:
        return version_refusal(_version_answer(program, os.stat(program).st_mtime_ns))

    def prepare(self, program: str, cwd: Path, env: Mapping[str, str]) -> tuple[str, ...]:
        return isolation(program, cwd, env)

    def launch(self, run: Run) -> Launch:
        sandbox, env = ["-s", "workspace-write" if run.write else "read-only"], {}
        if PROJECT_ONLY & run.demands:
            sandbox, env = project_only(run), {"TMPDIR": str((run.job_dir / "tmp").resolve())}
        argv = [run.program, "exec", "--json", "--color", "never", *sandbox, "-C", str(run.cwd), "--skip-git-repo-check", "--ephemeral", *run.prepared]
        if "no_network" in run.demands:          # its sandbox closes the network to commands, but the web search runs at the provider
            argv += ["-c", 'web_search="disabled"']
        if run.model:
            argv += ["-m", run.model]
        return Launch([*argv, "-"], run.prompt(), stdin=True, env=env)          # `-`: read the prompt from standard input

    def parse(self, stdout: str, *, context_dir: Path | None = None, cwd: Path | None = None) -> dict:
        text, model, err, parsed = None, None, None, False
        for ev in json_lines(stdout):
            parsed = True
            item, msg = ev.get("item") or {}, ev.get("msg") or {}
            for part in (ev, item, msg, ev.get("response") or {}):
                if isinstance(name := part.get("model"), str) and name.strip():
                    model = name.strip()
            if ev.get("type") == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
                text = item.get("text") or text
            elif ev.get("type") in ("error", "turn.failed"):
                e = ev.get("error") or ev
                err = str(e.get("message") if isinstance(e, dict) else e)
            if msg.get("type") == "agent_message":          # legacy event shape
                text = msg.get("message") or text
            elif msg.get("type") == "error":
                err = str(msg.get("message"))
        return answer(text, model, "reported in codex JSONL", err, parsed)


ADAPTER = Codex()
