"""OpenAI Codex as a worker: `codex exec`, inside its own kernel sandbox and without the user's MCP servers, plugins and connectors."""
from __future__ import annotations

import functools
import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .. import owned, platforms
from ..errors import fail
from ..staging import GUARDED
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


def _program_folder(program: str) -> Path:
    """The folder of Codex's own program, which must stay readable: Codex starts itself again inside its sandbox, so
    every command fails without it. Of the resolved program file the nearest parent named "@openai" if there is one,
    else the parent folder of the file."""
    p = Path(program).resolve()
    return next((d for d in p.parents if d.name == "@openai"), p.parent)


def project_only(run: Run) -> list[str]:
    """Options that let Codex's own kernel sandbox read only the project, instead of the whole disk as with `-s`. Before each run Codex
    itself shows that they work here: a command in this sandbox must be able to start, and must be explicitly denied reading or changing a file
    outside the project (or listing shared temporary folders). `:minimal`, the system folders, would also open the shared temporary folders,
    even for writing: the job gets its own instead."""
    linux = platforms.NAME == "linux"
    shared = ("/tmp", "/var/tmp") if linux else SHARED_TEMPORARY
    tools = () if linux else TOOL_FOLDERS                     # ":minimal" has /usr; only /usr/local is added, when it exists
    if linux and Path("/usr/local").exists():
        tools = ("/usr/local",)
    rules = {":minimal": "read", **dict.fromkeys(tools, "read"), **dict.fromkeys(shared, "deny"), str((run.job_dir / "tmp").resolve()): "write"}
    if linux:
        folder = _program_folder(run.program)
        home = platforms.user_home().resolve()
        own = Path(run.env.get("CODEX_HOME") or home / ".codex").resolve()          # with its login
        if any(folder == private or folder in private.parents for private in (home, own)):
            fail(f"Codex needs its own program folder {folder} readable to start itself again inside its sandbox, but it holds your home "
                 "folder or Codex's login, so a worker could read them", "isolation_unavailable")
        rules[str(folder)] = "read"
    if run.context_dir is not None:
        rules[str(Path(run.context_dir).resolve())] = "read"
    more = "".join(f",{json.dumps(d)}={json.dumps(access)}" for d, access in rules.items())
    # Codex itself closes `.git` and `.codex`. The other names that a tool obeys outside of the sandbox are closed here, as for the local worker.
    shut = "".join(f',{json.dumps(n)}="read"' for n in sorted(GUARDED)) if linux and run.write else ""
    options = ["-c", 'default_permissions="atlas"', "-c", "permissions.atlas.network.enabled=false",
               "-c", 'permissions.atlas.filesystem={":workspace_roots"={"."="%s"%s}%s}' % ("write" if run.write else "read", shut, more)]
    canary_text = "a worker must not be able to read this\n"
    canary = run.job_dir / "outside.txt"
    canary.write_text(canary_text, encoding="utf-8", newline="\n")

    shown = run.job_dir / "tmp" / "shown.txt"          # Linux says "no such file" for a hidden file and for a missing `cat`: first it must read one
    shown.write_text("shown\n", encoding="utf-8", newline="\n")

    planted = run.job_dir / "planted"                  # stands for a project: there a worker must be able to write, but not such a name
    planted.mkdir(exist_ok=True)

    def probe(*command: str, cwd: Path = run.cwd) -> subprocess.CompletedProcess[str]:
        return subprocess.run([run.program, "sandbox", *options, "--", *command], cwd=str(cwd), env=dict(run.env), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=ANSWER_SECONDS, encoding="utf-8")

    read_more = re.compile(r"no such file or directory", re.I) if linux else None
    write_more = re.compile(r"read-only file system", re.I) if linux else None

    def refused(*command: str, another: "re.Pattern[str] | None" = None, cwd: Path = run.cwd) -> bool:
        """The command failed, the canary's text was not shown, and the error is one this sandbox gives when it refuses.
        On Linux reading outside says "No such file or directory" (the file is not shown at all) and changing it says
        "Read-only file system"; listing a shared temporary folder counts only as a permission refusal, on both systems."""
        r = probe(*command, cwd=cwd)
        return (r.returncode != 0 and canary_text.strip() not in (r.stdout + r.stderr)
                and bool(_DENIED.search(r.stderr) or (another is not None and another.search(r.stderr))))

    try:
        held = (probe("/usr/bin/true").returncode == 0
                and (not linux or probe("/bin/cat", str(shown.resolve())).stdout == "shown\n")
                and refused("/bin/cat", str(canary), another=read_more)
                and refused("/usr/bin/touch", str(canary), another=write_more)
                and canary.read_text(encoding="utf-8") == canary_text          # changing it failed: the file itself keeps its content
                and all(refused("/bin/ls", d) for d in shared)
                and (not shut or (probe("/usr/bin/touch", "plain.txt", cwd=planted).returncode == 0
                                  and refused("/usr/bin/touch", ".envrc", another=write_more, cwd=planted))))
        seen = not (held and linux) or probe("/bin/ls", str(run.cwd)).returncode == 0
    except (OSError, subprocess.SubprocessError):
        held = seen = False
    finally:
        shown.unlink(missing_ok=True)
    if not held:
        fail("Codex could not show that its sandbox keeps a worker inside the project (`read_project_only`, `write_project_only`)", "isolation_unavailable")
    if not seen:
        fail(f"Codex cannot see {run.cwd} in its sandbox: on Linux /tmp and /var/tmp are closed to it, so a project there has no Codex workers", "isolation_unavailable")
    return options


class Codex(Adapter):
    omits_model = "cli omits model id"

    def refusal(self, program: str) -> str | None:
        return version_refusal(_version_answer(program, os.stat(program).st_mtime_ns))

    def prepare(self, program: str, cwd: Path, env: Mapping[str, str]) -> tuple[str, ...]:
        return isolation(program, cwd, env)

    def launch(self, run: Run) -> Launch:
        sandbox, env = ["-s", "workspace-write" if run.write else "read-only"], {}
        if PROJECT_ONLY & run.demands or platforms.NAME == "linux":       # on Linux `-s` was not tried: the proof runs for every run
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
