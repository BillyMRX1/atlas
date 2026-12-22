"""Execution: load (in-session) vs run (isolated delegated worker), jobs, results.

* load  — returns the specialist's instructions + skill references to the current
          session. No second model call, no isolation beyond the host's own.
* run   — resolve -> invokable -> workspace -> delegation -> isolation -> depth ->
          concurrency slot -> timeout -> argv (no shell) -> spawn in a new process
          group with a minimal environment -> compact result + opaque handle.

No fallback anywhere: an unavailable provider/model, auth failure, quota or
capability mismatch is an error with options, never a silent switch.

Logs never contain the task text or the output (events are redacted metadata).
Secrets are passed to a worker only in its environment, never on argv or disk.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import agents as _agents
from . import coordination, local_models, vsandbox
from .capture import GAP, Capture
from . import config
from . import policy as _policy
from . import resolver
from . import skills as _skills
from .events import log_event, now_iso
from .fsutil import atomic_write, digest_path, file_lock, read_json, write_json
from .paths import AtlasPaths, canonical, is_within, resolve_user_path, program_root
from .redact import redact, redact_obj

list_models = resolver.list_models

JOB_RE = re.compile(r"^j_[0-9a-f]{16}$")
CLIENT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
HANDLE_RE = re.compile(r"^r_[0-9a-f]{32}$")
PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
KILL_GRACE = 5.0
MAX_TASK_BYTES = 200_000
MAX_RESULT_READ = 200_000
PI_PROVIDER_ID = "atlas-local"
PI_KEY_ENV = "ATLAS_LOCAL_LLM_KEY"
SANDBOX_PROFILE = "local-worker.sb"
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL", "TMPDIR", "TZ")
EXECUTOR_ENV_KEEP = {"claude": ("CLAUDE_CONFIG_DIR",), "codex": ("CODEX_HOME",), "antigravity": (), "pi": ()}
CLAUDE_TOOLS_RO = "Read,Grep,Glob"
CLAUDE_TOOLS_RW = "Read,Grep,Glob,Edit,Write"
PI_TOOLS_RO = "read,grep,find,ls"
PI_TOOLS_RW = "read,grep,find,ls,edit,write"
READONLY_NOTE = ("READ-ONLY TASK: do not create, edit or delete files and do not run commands that change "
                 "state. Inspect and report only.")
LOAD_NOTE = ("loaded into the current session: no isolation beyond the host's own permissions; "
             "no second model call")
# ad-hoc runs (no agent): read-only workspace, no tools, sandbox required
ADHOC_PROFILE = {
    "id": None, "requirements": [],
    "execution": {"provider": "inherit", "model": "inherit", "allow_provider_override": True,
                  "allow_model_override": True, "allowed_providers": [], "sandbox_required": True,
                  "max_delegation_depth": 1, "max_concurrency": 1},
    "permissions": {"filesystem": "none", "network": "none", "mcp_tools": [], "tools": []},
}
ACTIVE = ("starting", "running")


# ------------------------------------------------------------------ helpers

def _fail(message: str, code: str, **details: Any):
    from .api import AtlasError
    raise AtlasError(message, code, **details)


def resolve(paths: AtlasPaths, agent: str | None = None, provider: str | None = None, model: str | None = None,
            caller: str | None = None, mode: str = "run", cwd: str | None = None,
            worker_policy: dict | None = None) -> dict:
    return resolver.resolve(paths, agent=agent, provider=provider, model=model, caller=caller, mode=mode,
                            cwd=cwd, worker_policy=worker_policy)


def _job_file(paths: AtlasPaths, job_id: str) -> Path:
    if not isinstance(job_id, str) or not JOB_RE.match(job_id):
        _fail("invalid job id", "invalid_job_id")
    return paths.jobs / f"{job_id}.json"


def _job_dir(paths: AtlasPaths, job_id: str) -> Path:
    _job_file(paths, job_id)
    return paths.jobs / job_id


def _update_job(paths: AtlasPaths, job_id: str, **fields: Any) -> dict:
    f = _job_file(paths, job_id)
    with file_lock(paths.jobs / ".lock"):
        rec = read_json(f, {}) or {}
        rec.update(fields)
        write_json(f, rec, 0o600)
    return rec


def _claim_ref(paths: AtlasPaths, ref: str, job_id: str) -> None:
    """Bind a caller's reference to this job before anything can start. A reference is used once."""
    d = paths.jobs / "refs"
    d.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = os.open(d / ref, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        _fail(f"client reference '{ref}' was already used", "duplicate_ref")
    with os.fdopen(fd, "w") as fh:
        fh.write(job_id)
        fh.flush()
        os.fsync(fh.fileno())


def find_job(paths: AtlasPaths, client_ref: str) -> dict | None:
    """The job started under this reference. None means no worker was or will be launched for it, provided the
    process that called `start` is gone: the job is recorded before its worker is spawned."""
    if not isinstance(client_ref, str) or not CLIENT_REF_RE.match(client_ref):
        _fail("invalid client reference", "invalid")
    try:
        job_id = (paths.jobs / "refs" / client_ref).read_text().strip()
    except FileNotFoundError:
        return None
    if not JOB_RE.match(job_id) or not _job_file(paths, job_id).is_file():
        return None
    return job(paths, job_id)


def _proc_start_time(pid: int | None) -> str | None:
    """Start time of a live process, as text that every Atlas process writes the same way (UTC, C locale)."""
    if not pid:
        return None
    try:
        r = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5,
                           env={"TZ": "UTC", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    s = " ".join(r.stdout.split())
    return s or None


def same_process(pid: int | None, start: str | None) -> bool:
    """That very process still runs: a pid alone may have been reused. If the system cannot tell right now, the
    answer is yes: taking living work for dead would start it a second time."""
    if not pid or not start:
        return False
    now = _proc_start_time(pid)
    if now is not None:
        return now == start
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # only unsignalable members remain (e.g. zombies already re-parented to launchd)
        return False


def _kill_group(pgid: int, grace: float | None = None, reap=None) -> dict:
    """SIGTERM the process group, SIGKILL after the grace period. `reap` (e.g.
    Popen.poll) lets the parent reap its own child so a zombie leader does not
    look alive."""
    grace = KILL_GRACE if grace is None else grace
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return {"pgid": pgid, "result": "already_gone"}
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if reap:
            reap()
        if not _group_alive(pgid):
            return {"pgid": pgid, "result": "terminated", "signal": "SIGTERM"}
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return {"pgid": pgid, "result": "terminated", "signal": "SIGTERM"}
    if reap:
        reap()
    return {"pgid": pgid, "result": "killed", "signal": "SIGKILL"}


def _acquire_slot(paths: AtlasPaths, provider: str, cap: int):
    if not PROVIDER_ID_RE.match(provider):
        _fail("invalid provider id", "invalid")
    d = paths.jobs / "slots"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    for n in range(max(cap, 0)):
        fh = open(d / f"{provider}.{n}", "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh, n
        except BlockingIOError:
            fh.close()
    return None, None


def local_resource(endpoint: str | None) -> str | None:
    """Machine-wide name of the model server behind a local endpoint, the same for every Atlas home."""
    at = config.local_endpoint(endpoint)
    return f"local-llm:{at[0]}:{at[1]}" if at else None


def _acquire_worker(paths: AtlasPaths, pid: str, prov: dict, cap: int):
    """A slot for this run. A model server is shared by all homes of this user, so its slot lives in the
    machine-wide coordination folder; everything else is limited per home. Raises coordination.Held."""
    resource = local_resource(prov.get("endpoint")) if prov.get("locality") == "local" else None
    if resource is None:
        return _acquire_slot(paths, pid, cap)
    fh = coordination.acquire(resource, slots=max(cap, 0) or 1, label=f"run via {pid}", owner=str(paths.root)) if cap > 0 else None
    return fh, (0 if fh else None)


def _hold_note(paths: AtlasPaths, hold: dict | None) -> str:
    """What to do about a hold whose own job has ended. Only a hint: a hold is never released on a guess."""
    by, resource = str((hold or {}).get("by") or ""), (hold or {}).get("resource")
    if not JOB_RE.match(by) or not _job_file(paths, by).is_file():
        return ""
    status = job(paths, by).get("status")
    if status in ACTIVE:
        return ""
    if any(r["resource"] == resource and r["in_use"] for r in coordination.status()):
        return f"; job {by} has ended ({status}) and the main model is being restored, try again shortly"
    return (f"; job {by} has ended ({status}) without removing it: check that the main model server answers, "
            f"then run `{paths.command(f'resources release {resource}')}`")


def _release_slot(fh) -> None:
    if fh is None:
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def _read_secret(paths: AtlasPaths, ref: str) -> str:
    """Resolve a secret reference. The value is returned to the caller only."""
    kind, _, rest = (ref or "").partition(":")
    if kind == "file":
        p = resolve_user_path(rest, paths.home)
        try:
            val = p.read_text().strip()
        except OSError as e:
            _fail(f"secret reference unreadable ({kind}:{rest}): {e.__class__.__name__}", "secret_unavailable")
    elif kind == "env":
        val = os.environ.get(rest, "")
    elif kind == "keychain":
        try:
            r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", rest, "-w"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as e:
            _fail(f"secret reference unreadable ({kind}:{rest}): {e.__class__.__name__}", "secret_unavailable")
        val = r.stdout.strip() if r.returncode == 0 else ""
    else:
        _fail(f"unsupported secret reference kind '{kind}' (supported: file:, env:, keychain:)", "secret_unavailable")
    if not val:
        _fail(f"secret reference {kind}:{rest} is empty", "secret_unavailable")
    return val


def _child_env(executor: str, depth: int, job_id: str, extra: dict | None = None) -> dict:
    env = {k: os.environ[k] for k in ENV_KEEP + EXECUTOR_ENV_KEEP.get(executor, ()) if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["ATLAS_DELEGATION_DEPTH"] = str(depth)
    env["ATLAS_JOB_ID"] = job_id
    env.update(extra or {})
    return env


_ALLOWED_EFFORT_OVERRIDES = frozenset({"none", "minimal", "low", "25", "50"})
_ALLOWED_THINKING_FLAGS = frozenset({"off", "minimal", "low", "medium", "high"})


def _narrow_effort(configured: str, requested: str) -> str:
    """Strictly narrow a configured reasoning effort; never widen above it."""
    if requested not in _ALLOWED_EFFORT_OVERRIDES:
        return configured
    if requested == "none":
        return "none"
    if configured == "none":
        return "none"
    if configured.isdigit() and requested.isdigit():
        return requested if int(requested) <= int(configured) else configured
    if requested == "low" and configured in {"medium", "high", "xhigh", "max"}:
        return "low"
    if requested == "minimal" and configured in {"low", "medium", "high", "xhigh", "max"}:
        return "minimal"
    return configured


def _pi_models(prov: dict, *, target_model: str | None = None,
               max_output_tokens: int | None = None,
               reasoning_effort_override: str | None = None) -> dict:
    """Pi's model file for one configured local provider. It names the key's variable, never the key."""
    models = []
    for m in prov.get("models") or []:
        max_tok = m.get("max_output_tokens", 8192)
        applies = target_model is None or m.get("id") == target_model
        if applies and max_output_tokens is not None:
            max_tok = min(max_tok, max_output_tokens)
        entry = {"id": m["id"], "name": f"{m['id']} (local, via Atlas)", "reasoning": bool(m.get("thinking_levels")),
                 "input": ["text", "image"] if "vision" in (m.get("capabilities") or []) else ["text"],
                 "contextWindow": m.get("context_window", 32768), "maxTokens": max_tok}
        if m.get("thinking_levels"):
            levels = dict(m["thinking_levels"])
            if applies and reasoning_effort_override is not None and isinstance(levels.get("low"), str):
                levels["low"] = _narrow_effort(levels["low"], reasoning_effort_override)
            entry["thinkingLevelMap"] = levels
        if m.get("pi_compat"):
            entry["compat"] = m["pi_compat"]
        models.append(entry)
    return {"providers": {PI_PROVIDER_ID: {"name": "Atlas local model", "baseUrl": prov.get("endpoint") or "", "api": "openai-completions",
                                           "apiKey": f"${PI_KEY_ENV}", "models": models}}}


def _pi_agent_dir(paths: AtlasPaths, prov: dict, *, job_dir: Path | None = None,
                  target_model: str | None = None, max_output_tokens: int | None = None,
                  reasoning_effort_override: str | None = None) -> Path:
    """Atlas-owned Pi agent dir (state/pi-agent, or isolated job_dir/agent when narrowed per job)."""
    src = paths.providers / "pi-agent" / "settings.json"
    if not src.is_file():
        _fail(f"missing Pi agent template {src}", "provider_unavailable")
    if max_output_tokens is not None or reasoning_effort_override is not None:
        if job_dir is None:
            _fail("job_dir required for narrowed Pi model settings", "invalid")
        dst = job_dir / "agent"
        dst.mkdir(parents=True, exist_ok=True)
        os.chmod(dst, 0o700)
        models_doc = _pi_models(prov, target_model=target_model,
                                max_output_tokens=max_output_tokens,
                                reasoning_effort_override=reasoning_effort_override)
    else:
        dst = paths.state / "pi-agent"
        dst.mkdir(parents=True, exist_ok=True)
        os.chmod(dst, 0o700)
        models_doc = _pi_models(prov)
    for name, data in (("settings.json", src.read_bytes()), ("models.json", (json.dumps(models_doc, indent=2) + "\n").encode())):
        cur = (dst / name).read_bytes() if (dst / name).is_file() and not (dst / name).is_symlink() else None
        if cur != data:
            atomic_write(dst / name, data, 0o600)
    return dst


def _sbpl_regex_escape(s: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", s)


# ------------------------------------------------------------- argv builders

def _build_claude(bin_: str, *, model, write, fs, instructions, job_dir: Path, cwd) -> tuple[list, bool]:
    mcp = job_dir / "mcp.json"
    write_json(mcp, {"mcpServers": {}}, 0o600)
    tools = "" if fs == "none" else (CLAUDE_TOOLS_RW if write else CLAUDE_TOOLS_RO)
    argv = [bin_, "-p", "--output-format", "json", "--no-session-persistence", "--restricted",
            "--strict-mcp-config", "--mcp-config", str(mcp),
            "--tools", tools]
    if tools:
        argv += ["--allowedTools", tools]
    argv += ["--permission-mode", "dontAsk", "--permission-prompts", "none"]
    if model:
        argv += ["--model", model]
    if instructions:
        argv += ["--append-system-prompt", instructions]
    return argv, True        # prompt on stdin


CODEX_LIST_TIMEOUT = 20
CODEX_NO_EXTRAS = ["-c", "features.plugins=false", "-c", "features.apps=false"]


def _codex_version(answer: str) -> None:
    """Refuse a Codex that is too old, or whose version cannot be told, as a worker."""
    if why := resolver.codex_refusal(answer):
        _fail(why, "isolation_unavailable")


def _codex_isolation(bin_: str, cwd, env: dict) -> list[str]:
    """Options that keep the user's MCP servers, plugins and account connectors from a Codex worker, as for the other workers.
    Codex starts servers without the worker's environment, so the Atlas gateway among them could not tell that a worker calls.
    Codex itself is asked, in the worker's folder, because servers can come from several settings files; and asked again afterwards."""
    def ask(*args: str) -> str:
        p = subprocess.Popen([bin_, *args], cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, err = p.communicate(timeout=CODEX_LIST_TIMEOUT)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)          # with anything it started
            p.communicate()
            _fail(f"Codex did not answer `{args[-1] if len(args) == 1 else 'mcp list'}` within {CODEX_LIST_TIMEOUT} s, which Atlas asks before it starts a worker", "provider_unavailable")
        if p.returncode:
            raise ValueError((err.strip().splitlines() or ["no reason given"])[0][:200])
        return out

    def enabled(options: list[str]) -> list[str]:
        return [s["name"] for s in json.loads(ask(*options, "mcp", "list", "--json")) if s.get("enabled", True)]
    try:
        _codex_version(ask("--version"))
        options = CODEX_NO_EXTRAS + [x for n in enabled(CODEX_NO_EXTRAS) for x in ("-c", f"mcp_servers.{n}.enabled=false")]
        left = enabled(options) if len(options) > len(CODEX_NO_EXTRAS) else []
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as e:
        _fail(f"cannot find out which MCP servers Codex would give the worker: {e}", "isolation_unavailable")
    if left:
        _fail(f"cannot keep these MCP servers of your Codex settings from the worker: {', '.join(left)}", "isolation_unavailable")
    return options


def _build_codex(bin_: str, *, model, write, fs, instructions, job_dir: Path, cwd, isolation=None) -> tuple[list, bool]:
    argv = [bin_, "exec", "--json", "--color", "never", "-s", "workspace-write" if write else "read-only",
            "-C", str(cwd), "--skip-git-repo-check", "--ephemeral", *(isolation or [])]
    if model:
        argv += ["-m", model]
    argv.append("-")         # read the prompt from stdin
    return argv, True


def _build_agy(bin_: str, *, model, write, fs, instructions, job_dir: Path, cwd) -> tuple[list, bool]:
    argv = [bin_, "--output-format", "json", "--mode", "accept-edits" if write else "plan"]
    if model:
        argv += ["--model", model]
    argv.append("-p")        # prompt appended by caller as the last argument
    return argv, False


def _pi_install(program: Path) -> Path:
    """The folder with Pi's own code, which the worker must be able to read. For an npm install that is exactly Pi's
    package folder, never the other packages beside it; Pi's own installer uses <prefix>/install next to <prefix>/bin."""
    parts = program.parts
    if "node_modules" in parts:
        i = len(parts) - 1 - parts[::-1].index("node_modules")
        n = i + (3 if parts[i + 1].startswith("@") else 2)
        if n < len(parts):
            return Path(*parts[:n])
    return program.parent.parent / "install"


def _build_pi(bin_: str, *, model, write, fs, instructions, job_dir: Path, cwd, paths: AtlasPaths,
              agent_dir: Path, endpoint: str | None = None, child_path: str | None = None,
              no_tools: bool = False, thinking: str = "low") -> tuple[list, bool]:
    if thinking not in _ALLOWED_THINKING_FLAGS:
        _fail(f"invalid thinking level: {thinking}", "invalid")
    work = Path(cwd) if write else job_dir / "work"
    prof = (paths.sandbox / SANDBOX_PROFILE).resolve()
    if not prof.is_file():
        _fail(f"sandbox profile missing: {prof}", "isolation_unavailable")
    ad = agent_dir.resolve()
    node_runtime = Path.home() / ".local" / "share" / "pi-node"
    path_node = Path(shutil.which("node", path=child_path) or "/usr/bin/node").resolve()
    project_read = Path(cwd).resolve() if fs != "none" else work.resolve()
    at = config.local_endpoint(endpoint)
    llm = f"localhost:{at[1]}" if at else "localhost:1"          # the worker reaches its model server and nothing else
    # the owner's protected paths become kernel rules too, whatever project they are nested in
    guarded = [canonical(p) for p in config.protected_paths(paths)]
    rules = prof.read_text() + "".join(f'\n(deny file-read* file-write* (subpath (param "GUARD{i}")))' for i in range(len(guarded)))
    program = program_root(paths)
    held = vsandbox.folders_between(work, [*guarded, paths.root, program])       # renaming one would move a closed folder out of its rule
    rules += "".join(f'\n(deny file-write-unlink (literal (param "HELD{i}")))' for i in range(len(held)))
    guard_params = [x for i, g in enumerate(guarded) for x in ("-D", f"GUARD{i}={g}")]
    guard_params += [x for i, h in enumerate(held) for x in ("-D", f"HELD{i}={h}")]
    argv = [resolver.SANDBOX_EXEC, "-p", rules,
            "-D", f"HOME={Path.home().resolve()}", "-D", f"WORK_DIR={work.resolve()}",
            "-D", f"PROJECT_READ={project_read}", "-D", f"PI_BIN={Path(bin_).resolve()}",
            "-D", f"PI_INSTALL={_pi_install(Path(bin_).resolve())}", "-D", f"PI_NODE={node_runtime.resolve()}",
            "-D", f"PATH_NODE={path_node}",
            "-D", f"JOB_DIR={job_dir.resolve()}", "-D", f"AGENT_DIR={ad}",
            "-D", f"AGENT_DIR_RE={_sbpl_regex_escape(str(ad))}", "-D", f"ATLAS_ROOT={paths.root.resolve()}",
            "-D", f"ATLAS_SOURCE={program}", "-D", f"WORK_DIR_RE={_sbpl_regex_escape(str(work.resolve()))}", "-D", f"LLM={llm}", *guard_params,
            bin_, "-p", "--mode", "json", "--no-session", "--offline", "--no-extensions", "--no-skills",
            "--no-prompt-templates", "--no-themes", "--no-mcp", "--no-approve",
            "--provider", PI_PROVIDER_ID, "--model", model, "--thinking", thinking]
    argv += ["--no-tools"] if (fs == "none" or no_tools) else ["--tools", PI_TOOLS_RW if write else PI_TOOLS_RO]
    if instructions:
        argv += ["--append-system-prompt", instructions]
    argv.append("--")        # prompt appended by caller as the last argument
    return argv, False


# ------------------------------------------------------------- output parsing

def _jsonl(stdout: str):
    for line in stdout.split("\n"):          # not splitlines(): a JSON text may contain other line separators
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def _parse_claude(stdout: str) -> dict:
    obj = None
    try:
        obj = json.loads(stdout.strip())
    except ValueError:
        for ev in _jsonl(stdout):
            if ev.get("type") == "result":
                obj = ev
    if not isinstance(obj, dict):
        return {"text": None, "observed_model": None, "error": None, "parsed": False}
    mu = obj.get("modelUsage") or {}
    observed = ",".join(sorted(mu)) if isinstance(mu, dict) and mu else None
    err = None
    if obj.get("is_error") or (obj.get("subtype") not in (None, "success")):
        err = str(obj.get("result") or obj.get("subtype") or "error")
    return {"text": obj.get("result") if isinstance(obj.get("result"), str) else None,
            "observed_model": observed, "model_verification": "observed (modelUsage)" if observed else None,
            "error": err, "parsed": True}


def _parse_codex(stdout: str) -> dict:
    text, model, err, parsed = None, None, None, False
    for ev in _jsonl(stdout):
        parsed = True
        t = ev.get("type")
        item = ev.get("item") or {}
        msg = ev.get("msg") or {}
        resp = ev.get("response") or {}
        for cand in (ev.get("model"), item.get("model"), msg.get("model"), resp.get("model")):
            if isinstance(cand, str) and cand.strip():
                model = cand.strip()
        if t == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
            text = item.get("text") or text
        elif t in ("error", "turn.failed"):
            e = ev.get("error") or ev
            err = str(e.get("message") if isinstance(e, dict) else e)
        if msg.get("type") == "agent_message":          # legacy event shape
            text = msg.get("message") or text
        elif msg.get("type") == "error":
            err = str(msg.get("message"))
    verification = "reported in codex JSONL" if model else None
    return {"text": text, "observed_model": model, "model_verification": verification, "error": err, "parsed": parsed}


def _parse_pi(stdout: str) -> dict:
    """`ended`: Pi said that the run is over. `damaged`: the newest assistant message could not be read."""
    text, model, err, parsed, stop, last, ended, damaged = None, None, None, False, None, None, False, False
    image_reads, read_calls = set(), {}
    for line in stdout.split("\n"):
        try:
            ev = json.loads(line)
        except ValueError:
            damaged = damaged or line.startswith('{"type":"message_end","message":{"role":"assistant"')
            continue
        if not isinstance(ev, dict):
            continue
        parsed, kind = True, ev.get("type")
        if kind == "tool_execution_start" and ev.get("toolName") == "read":
            tool_id, args = ev.get("toolCallId"), ev.get("args")
            if (isinstance(tool_id, str) and isinstance(args, dict) and isinstance(args.get("path"), str)
                    and 0 < len(args["path"]) <= 4096 and "\0" not in args["path"]):
                read_calls[tool_id] = args["path"]
        elif kind == "tool_execution_end" and ev.get("toolName") == "read" and ev.get("isError") is False:
            tool_id, result = ev.get("toolCallId"), ev.get("result")
            if (isinstance(tool_id, str) and tool_id in read_calls and isinstance(result, dict)
                    and isinstance(result.get("content"), list)
                    and any(isinstance(c, dict) and c.get("type") == "image" and c.get("data")
                            for c in result["content"])):
                image_reads.add(read_calls[tool_id])
        if kind in ("agent_end", "agent_settled"):
            ended = not ev.get("willRetry")
        elif kind in ("agent_start", "turn_start", "message_start"):
            ended = False
        msgs = [ev.get("message") or {}] if kind == "message_end" else (ev.get("messages") or []) if kind == "agent_end" else []
        for m in msgs:
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            model, damaged = m.get("responseModel") or m.get("model") or model, False
            if m.get("stopReason") == "error":
                err = str(m.get("errorMessage") or "provider error")
            t = "".join(c.get("text", "") for c in m.get("content") or [] if isinstance(c, dict) and c.get("type") == "text")
            stop, last = m.get("stopReason"), t
            if t.strip():
                text = t
    return {"text": text, "observed_model": model, "stop": stop, "ended": ended, "damaged": damaged, "empty": not (last or "").strip(),
            "model_verification": "reported by Pi (assistant message model/responseModel)" if model else None,
            "error": err, "parsed": parsed, "image_reads": sorted(image_reads)}


def _parse_agy(stdout: str) -> dict:
    """agy JSON output shape is not verified (no real run); accept common keys."""
    obj = None
    try:
        obj = json.loads(stdout.strip())
    except ValueError:
        evs = list(_jsonl(stdout))
        obj = evs[-1] if evs else None
    if not isinstance(obj, dict):
        return {"text": None, "observed_model": None, "error": None, "parsed": False}
    text = next((obj[k] for k in ("result", "response", "text", "output") if isinstance(obj.get(k), str)), None)
    model = obj.get("model") if isinstance(obj.get("model"), str) else None
    err = str(obj.get("error")) if obj.get("error") else None
    return {"text": text, "observed_model": model, "model_verification": "reported in agy JSON" if model else None,
            "error": err, "parsed": True}


PARSERS = {"claude": _parse_claude, "codex": _parse_codex, "pi": _parse_pi, "antigravity": _parse_agy}
_AUTH = re.compile(r"(?i)\b401\b|unauthori[sz]ed|not logged in|login required|please (run|use) .{0,20}login|invalid api key|authentication (failed|required)")
_QUOTA = re.compile(r"(?i)\b429\b|rate.?limit|quota|usage limit|too many requests|insufficient credit")
_MODEL = re.compile(r"(?i)model .{0,40}(not found|not available|not supported|does not exist)|unknown model|invalid model")


def _classify(rc, timed_out: bool, cancelled: bool, parsed: dict, stderr: str) -> str | None:
    if cancelled:
        return "cancelled"
    if timed_out:
        return "timeout"
    if rc == 0 and not parsed.get("error") and parsed.get("text"):
        return None
    blob = f"{parsed.get('error') or ''}\n{stderr[-4000:]}"
    if _AUTH.search(blob):
        return "auth"
    if _QUOTA.search(blob):
        return "quota"
    if _MODEL.search(blob):
        return "model_unavailable"
    if rc != 0:
        return "nonzero_exit"
    return "provider_error" if parsed.get("error") else "no_output"


# ----------------------------------------------------------------- results

def _unfinished(executor: str, parsed: dict, log: str, output: dict) -> str | None:
    """Why there is no proof that this is the worker's final answer, else None."""
    if gap := output.get("missing_bytes"):          # the answer counts only if it is in the end that was kept
        end = PARSERS.get(executor, _parse_codex)(log.rsplit(GAP % gap, 1)[-1])
        if not end.get("text") and not (executor == "pi" and end.get("ended") and end.get("stop")):
            return "the worker wrote more than Atlas keeps, and its final answer is not in the part that was kept"
    if executor != "pi":
        return "a leftover process still held the output open, so the end of the answer is not certain" if output.get("still_open") else None
    if parsed.get("damaged"):
        return "the worker's last message arrived damaged"
    if parsed.get("stop") in ("toolUse", "aborted"):
        return f"the worker stopped before its final answer (its last message ended with '{parsed['stop']}')"
    if parsed.get("stop") == "length":
        return "the final answer was cut off by the model's output limit"
    if not parsed.get("ended"):
        return "the worker's output stopped before it reported the end of the run"
    return None


def _redact_log(log: str, secret_values: list[str]) -> str:
    """Mask event by event, so that every stored event stays readable. Masking the raw text could swallow the
    backslash of an escaped quote and make the event that held the answer unreadable."""
    out, plain = [], []
    for line in log.split("\n"):
        try:
            event = json.loads(line) if line.startswith("{") else None
        except ValueError:
            event = None
        if not isinstance(event, dict):
            plain.append(line)               # plain text stays together: a private key spans several lines
            continue
        if plain:
            out.append(_redact_all("\n".join(plain), secret_values))
            plain = []
        safe = json.dumps(redact_obj(event), ensure_ascii=False, separators=(",", ":"))
        strict = _redact_all(safe, secret_values)
        try:
            json.loads(strict)
        except ValueError:                   # keep it readable; its texts are masked already, the key value is added
            strict = safe
            for v in secret_values:
                strict = strict.replace(v, "[REDACTED]") if v and len(v) >= 4 else strict
        out.append(strict)
    if plain:
        out.append(_redact_all("\n".join(plain), secret_values))
    return "\n".join(out)


def _redact_all(text: str, secret_values: list[str]) -> str:
    for s in secret_values:
        if s and len(s) >= 4:
            text = text.replace(s, "[REDACTED]")
    return redact(text)


def _store_result(paths: AtlasPaths, job_id: str, text: str, stdout: str, stderr: str) -> tuple[str, dict]:
    paths.results.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.results, 0o700)
    handle = "r_" + secrets.token_hex(16)
    retention = int(config.policy(paths)["results"].get("retention_hours", 72))
    created = datetime.now(timezone.utc)
    meta = {"handle": handle, "job_id": job_id, "created_at": created.isoformat(timespec="seconds"),
            "expires_at": (created + timedelta(hours=retention)).isoformat(timespec="seconds"),
            "bytes": len(text.encode())}
    atomic_write(paths.results / f"{handle}.txt", text, 0o600)
    atomic_write(paths.results / f"{handle}.stdout.txt", stdout, 0o600)
    atomic_write(paths.results / f"{handle}.stderr.txt", stderr[-65536:], 0o600)
    write_json(paths.results / f"{handle}.json", meta, 0o600)
    return handle, meta


def _expired(meta: dict) -> bool:
    try:
        return datetime.fromisoformat(meta["expires_at"]) <= datetime.now(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return True


def _delete_result(paths: AtlasPaths, handle: str) -> None:
    for suffix in (".txt", ".stdout.txt", ".stderr.txt", ".json"):
        try:
            (paths.results / f"{handle}{suffix}").unlink()
        except FileNotFoundError:
            pass


def prune_results(paths: AtlasPaths) -> int:
    n = 0
    if not paths.results.is_dir():
        return 0
    for f in paths.results.glob("r_*.json"):
        h = f.stem
        if HANDLE_RE.match(h) and _expired(read_json(f, {}) or {}):
            _delete_result(paths, h)
            n += 1
    return n


def result(paths: AtlasPaths, handle: str, offset: int = 0, limit: int = 20000) -> dict:
    """Authorized raw retrieval of a stored (redacted) result by opaque handle."""
    if not isinstance(handle, str) or not HANDLE_RE.match(handle):
        _fail("invalid result handle", "invalid_handle")
    meta = read_json(paths.results / f"{handle}.json")
    if not meta:
        _fail("no such result (unknown or expired handle)", "not_found")
    if _expired(meta):
        _delete_result(paths, handle)
        _fail(f"result expired at {meta.get('expires_at')} (retention policy)", "expired")
    offset = max(int(offset or 0), 0)
    limit = min(max(int(limit or 0), 1), MAX_RESULT_READ)
    data = (paths.results / f"{handle}.txt").read_bytes()
    chunk = data[offset:offset + limit]
    end = offset + len(chunk)
    return {"handle": handle, "job_id": meta.get("job_id"), "offset": offset, "returned_bytes": len(chunk),
            "total_bytes": len(data), "content": chunk.decode("utf-8", errors="replace"),
            "next_offset": end if end < len(data) else None, "eof": end >= len(data),
            "expires_at": meta.get("expires_at")}


# ---------------------------------------------------------------- supervise

def _drain(stream, capture: Capture) -> None:
    while chunk := stream.read1(65536):
        capture.feed(chunk)
    stream.close()


def _supervise(paths: AtlasPaths, spec: dict, slot_fh=None, project_lock: list | None = None, lock_fds: list[int] | tuple = ()) -> dict:
    """Spawn the worker, enforce the timeout (process-group kill), store the
    result and record the job. Used in-process (wait=True) or by the detached
    `python -m atlas_core.runner --supervise <job>` process (wait=False)."""
    job_id = spec["job_id"]
    secrets_ = spec.get("secret_values") or []
    t0 = time.monotonic()
    out, err = Capture(spec["executor"]), Capture(head=65536, tail=196608)
    timed_out = False
    rc = None
    proc = None
    lease = None
    def finish(**kwargs):
        nonlocal lease
        if lease is not None:
            try:
                lease.close()
            except local_models.SwitchError as exc:
                kwargs["error_category"] = "model_switch_failed"
                kwargs["stderr"] += "\n" + str(exc)
            finally:
                if lease.proc.poll() is not None:
                    lease = None
            kwargs["duration"] = time.monotonic() - t0
        return _finish(paths, spec, **kwargs)
    try:
        if (read_json(_job_file(paths, job_id), {}) or {}).get("cancel_requested"):
            return finish(rc=None, stdout="", stderr="", timed_out=False,
                           duration=time.monotonic() - t0)
        authorization = spec.get("authorization")
        if not authorization or any(digest_path(Path(path)) != digest for path, digest in authorization.items()):
            return finish(rc=None, stdout="", stderr="authorization changed before launch",
                           timed_out=False, duration=time.monotonic() - t0, error_category="configuration_changed")
        if spec.get("model_switch"):
            if slot_fh is None:
                return finish(rc=None, stdout="", stderr="model switch requires an exclusive slot",
                              timed_out=False, duration=time.monotonic() - t0, error_category="model_switch_failed")
            try:
                lease = local_models.Lease(spec["model_switch"], slot_fh.fileno(), paths.jobs / job_id / "model-switch.log")
                lease.wait_ready(lambda: bool((read_json(_job_file(paths, job_id), {}) or {}).get("cancel_requested")),
                                 spec["timeout"])
            except (local_models.SwitchError, OSError, ValueError) as exc:
                cancelled = bool((read_json(_job_file(paths, job_id), {}) or {}).get("cancel_requested"))
                timed_out = time.monotonic() - t0 >= spec["timeout"]
                return finish(rc=None, stdout="", stderr=str(exc), timed_out=timed_out,
                              duration=time.monotonic()-t0,
                              error_category=None if cancelled or timed_out else "model_switch_failed")
            if (read_json(_job_file(paths, job_id), {}) or {}).get("cancel_requested"):
                return finish(rc=None, stdout="", stderr="", timed_out=False, duration=time.monotonic()-t0)
        try:
            proc = subprocess.Popen(spec["argv"], cwd=spec["cwd"], env=spec["env"],
                                    stdin=subprocess.PIPE if spec.get("stdin") is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True, close_fds=True,
                                    pass_fds=lock_fds)      # the project stays locked while the worker can write
        except OSError as e:
            return finish(rc=None, stdout="", stderr=f"spawn failed: {e.__class__.__name__}",
                           timed_out=False, duration=time.monotonic() - t0, spawn_error=True)
        _update_job(paths, job_id, status="running", pid=proc.pid, pgid=proc.pid,
                    start_time=_proc_start_time(proc.pid), started_at=now_iso())
        threads = [threading.Thread(target=_drain, args=(proc.stdout, out), daemon=True),
                   threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True)]
        if spec.get("stdin") is not None:
            def _feed():
                try:
                    proc.stdin.write(spec["stdin"].encode())
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            threads.append(threading.Thread(target=_feed, daemon=True))
        for t in threads:
            t.start()
        # a cancel may have been requested before the pid was recorded
        if (read_json(_job_file(paths, job_id), {}) or {}).get("cancel_requested"):
            _kill_group(proc.pid, reap=proc.poll)
        try:
            rc = proc.wait(timeout=max(0.01, spec["timeout"] - (time.monotonic()-t0)) if lease else spec["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc.pid, reap=proc.poll)
            rc = proc.wait()
        # sweep: leftover members of the (Atlas-owned) group, e.g. backgrounded grandchildren
        if _group_alive(proc.pid):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for t in threads:
            t.join(timeout=5)
        return finish(rc=rc, stdout=out.close().log(), stderr=err.close().log(), timed_out=timed_out,
                       duration=time.monotonic() - t0, output={**out.report(), **({"still_open": True} if threads[0].is_alive() else {})})
    except BaseException as e:            # never leave a worker running unwatched, or a job that claims to be active
        if proc is not None and proc.poll() is None:
            _kill_group(proc.pid, reap=proc.poll)
        _close_job(paths, job_id, "failed", "supervisor_error", f"supervision failed: {e.__class__.__name__}")
        raise
    finally:
        if lease is not None:
            try:
                lease.close()
            except (local_models.SwitchError, OSError, ValueError):
                pass
        if lease is not None and lease.proc.poll() is None and slot_fh is not None:
            # Closing only our descriptor preserves the guardian's inherited flock.
            slot_fh.close()
        else:
            _release_slot(slot_fh)
        coordination.unlock_project(project_lock)
        secrets_.clear()


def _close_job(paths: AtlasPaths, job_id: str, status: str, category: str, error: str) -> dict:
    """End a job that still claims to be active. A result recorded meanwhile always wins."""
    with file_lock(paths.jobs / ".lock"):
        f = _job_file(paths, job_id)
        rec = read_json(f, {}) or {}
        if rec.get("status") in ACTIVE:
            rec.update(status=status, error_category=category, error=error, ended_at=now_iso())
            write_json(f, rec, 0o600)
    return rec


def _finish(paths: AtlasPaths, spec: dict, *, rc, stdout: str, stderr: str, timed_out: bool, duration: float,
            spawn_error: bool = False, error_category: str | None = None, output: dict | None = None) -> dict:
    job_id = spec["job_id"]
    sv = spec.get("secret_values") or []
    stdout_r = _redact_log(stdout, sv)
    stderr_r = _redact_all(stderr, sv)
    parsed = PARSERS.get(spec["executor"], _parse_codex)(stdout)          # read first, mask what was read
    for k in ("text", "error", "observed_model"):
        if isinstance(parsed.get(k), str):
            parsed[k] = _redact_all(parsed[k], sv)
    text = parsed.get("text")
    if text is None and not parsed.get("parsed") and stdout_r.strip():
        text = stdout_r                  # unparseable: keep the raw (redacted) output as the result
    text = text or ""
    rec0 = read_json(_job_file(paths, job_id), {}) or {}
    cancelled = bool(rec0.get("cancel_requested"))
    category = error_category or ("spawn_failed" if spawn_error else _classify(rc, timed_out, cancelled, parsed, stderr_r))
    notes = list((rec0.get("notes") or []))
    if gap := (output or {}).get("missing_bytes"):
        notes.append(f"{gap} bytes from the middle of the worker's log were not kept (size limit); the beginning and the end were")
    if (output or {}).get("still_open"):
        notes.append("a leftover process still held the worker's output open when the job ended; anything it wrote later is not included")
    if category in (None, "no_output"):
        if why := _unfinished(spec["executor"], parsed, stdout, output or {}):
            category, parsed["error"] = "incomplete_output", why
        elif spec["executor"] == "pi" and parsed.get("empty"):
            category = "empty_answer"
            parsed["error"] = "the worker finished normally but its final message is empty" + ("; the result is its last earlier remark" if text else "")
    if category is None and spec.get("model_switch") and parsed.get("observed_model") != spec["model_switch"]["model"]:
        category = "model_mismatch"
        parsed["error"] = "the on-demand worker did not report the selected model"
    status = "cancelled" if cancelled else "timeout" if timed_out else "succeeded" if category is None else "failed"
    # The caller asked to keep only the parsed, masked answer: Pi's JSON stream
    # may contain private source or base64 image pixels.
    if not spec.get("retain_raw_trace", True):
        if not parsed.get("parsed"):
            text = ""
        stdout_r, stderr_r = "", ""
    handle, meta = _store_result(paths, job_id, text, stdout_r, stderr_r)
    cb = int(spec.get("compact_bytes") or 4000)
    raw = text.encode()
    compact = raw[:cb].decode("utf-8", errors="ignore")
    observed = parsed.get("observed_model")
    if parsed.get("model_verification"):
        verification = parsed["model_verification"]
    elif parsed.get("parsed") and spec["executor"] == "codex":
        verification = (
            f"unverified (cli omits model id; requested {spec['requested_model']})" if spec["requested_model"] != "inherit"
            else "unverified (inherited: cli omits model id)")
    else:
        verification = (
            f"unverified (requested {spec['requested_model']})" if spec["requested_model"] != "inherit"
            else "unverified (inherited: harness default model)")
    err_msg = None
    if category:
        detail = parsed.get("error") or stderr_r.strip()[-300:]
        err_msg = f"{category}: {detail}" if detail else category
    # Persist only the verification flag; never expose image bytes or tool paths.
    cwd = Path(spec["cwd"]).resolve()
    expected_images = {cwd / "image.png", cwd / "image.jpg"}
    visual_image_read = False
    for name in parsed.get("image_reads", ()):
        try:
            if (cwd / name).resolve() in expected_images:
                visual_image_read = True
        except (OSError, ValueError):
            continue
    rec = _update_job(paths, job_id, status=status, ended_at=now_iso(), duration_s=round(duration, 2),
                      visual_image_read=visual_image_read,
                      exit_code=rc, error_category=category, error=err_msg, observed_model=observed,
                      model_verification=verification, handle=handle, result_bytes=len(raw),
                      compact=compact, truncated=len(raw) > cb, expires_at=meta["expires_at"], notes=notes, output=output)
    log_event(paths, "run.finished", job=job_id, agent=spec.get("agent"), provider=spec["provider"],
              requested_model=spec["requested_model"], observed_model=observed or verification,
              account_mode=spec.get("account_mode"), duration_s=round(duration, 2), status=status,
              error_category=category, exit_code=rc, caller=spec.get("caller"), depth=spec.get("depth"),
              readonly=not spec.get("write"))
    return rec


# -------------------------------------------------------------------- start

def _public(rec: dict) -> dict:
    keys = ("job_id", "status", "agent", "provider", "requested_model", "observed_model", "model_verification", "visual_image_read",
            "caller", "cwd", "write", "account_mode", "isolation", "timeout_s", "created_at", "started_at",
            "ended_at", "duration_s", "exit_code", "error_category", "error", "notes", "depth", "pid", "pgid",
            "cancel_requested", "argv", "worker_policy", "client_ref", "output")
    out = {k: rec.get(k) for k in keys if k in rec}
    if rec.get("handle"):
        out["result"] = {"compact": rec.get("compact", ""), "handle": rec["handle"], "truncated": rec.get("truncated"),
                         "bytes": rec.get("result_bytes"), "expires_at": rec.get("expires_at")}
    return out


def _refuse(paths: AtlasPaths, code: str, message: str, **ctx: Any):
    log_event(paths, "run.refused", status="refused", code=code,
              **{k: v for k, v in ctx.items() if k in ("agent", "provider", "caller", "requested_model")})
    _fail(message, code, **ctx)


def start(paths: AtlasPaths, agent: str | None = None, task: str = "", cwd: str | None = None,
          provider: str | None = None, model: str | None = None, caller: str | None = None,
          readonly: bool = True, wait: bool = True, timeout: int | None = None,
          worker_policy: dict | None = None, client_ref: str | None = None, project_lock: list | None = None,
          worker_search_path: str | None = None, retain_raw_trace: bool = True,
          no_tools: bool = False, max_output_tokens: int | None = None,
          reasoning_effort_override: str | None = None) -> dict:
    """Run one delegated worker. `client_ref` lets a caller that crashed find out whether its job was started
    (`find_job`). `project_lock` is a lock the caller already holds on this project (a verified loop)."""
    if project_lock is not None and not wait:
        _fail("a caller that holds the project lock must wait for the run", "invalid")
    if client_ref is not None and not CLIENT_REF_RE.match(client_ref):
        _fail("invalid client reference", "invalid")
    if max_output_tokens is not None and (isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int) or max_output_tokens <= 0):
        _fail("max_output_tokens must be a positive integer", "invalid")
    if reasoning_effort_override is not None and reasoning_effort_override not in _ALLOWED_EFFORT_OVERRIDES:
        _fail("invalid reasoning_effort_override", "invalid")
    paths.ensure_private_dirs()
    inputs = [paths.config / name for name in ("policy.yaml", "projects.yaml", "providers.yaml")]
    inputs += [paths.sandbox / SANDBOX_PROFILE, paths.defaults / "policy.yaml", paths.defaults / "providers.yaml", config.policy_approval_file(paths)]
    inputs += [paths.state / "worker_policies.json", paths.state / "project_approvals.json"]
    if agent:
        inputs.extend((_agents.agent_dir(paths, agent), paths.lifecycle / f"{agent}.json"))
    authorization = {str(path): digest_path(path) for path in inputs}
    pol = config.policy(paths)
    if not isinstance(task, str) or not task.strip():
        _fail("task text is required", "invalid")
    if len(task.encode()) > MAX_TASK_BYTES:
        _fail(f"task larger than {MAX_TASK_BYTES} bytes", "invalid")
    prune_results(paths)
    # 1. resolve
    profile = ADHOC_PROFILE
    if agent:
        st = _agents.get_agent(paths, agent, with_instructions=True)
        profile = st.get("profile") or {}
    res = resolver.resolve(paths, agent=agent, provider=provider, model=model, caller=caller, mode="run",
                           profile=profile, cwd=cwd, worker_policy=worker_policy)
    wp = res.get("worker_policy") or {}
    fb = res.get("fallback_action", "refuse")
    ctx = {"agent": agent, "provider": res.get("provider"), "caller": res.get("caller"),
           "requested_model": res.get("requested_model"), "fallback_action": fb,
           "worker_policy_mode": wp.get("mode", "inherit"), "worker_policy_source": wp.get("source", "default")}
    if not res["ok"]:
        e = res["errors"][0]
        _refuse(paths, e["code"], e["message"], resolution=res, **ctx)
    # 2. agent invokable (active + digest match)
    instructions = ""
    if agent:
        if not st.get("invokable"):
            _refuse(paths, "not_invokable", f"agent '{agent}' is not invokable: {st.get('status')} ({st.get('reason')})", **ctx)
        instructions = st.get("instructions_text") or ""
    ex = profile.get("execution") or {}
    perm = profile.get("permissions") or {}
    fs = perm.get("filesystem", "none")
    notes = []
    # 3. workspace
    if not cwd:
        _fail("cwd is required (an authorized project directory)", "invalid")
    cwdp = Path(cwd).expanduser()
    if not cwdp.is_dir():
        _fail(f"cwd is not a directory: {cwd}", "invalid")
    cwdp = canonical(cwdp)
    need_write = (not readonly) and fs == "workspace_write"
    if not readonly and not need_write:
        notes.append("the agent has no workspace_write grant: running read-only")
    proj, why = _policy.authorize_workspace(paths, cwdp, need_write=need_write)
    if proj is None:
        _refuse(paths, "workspace_unauthorized", why, **ctx)
    scope_why = _policy.authorize_agent_project(agent, profile, proj)
    if scope_why:
        _refuse(paths, "agent_scope_denied", scope_why, **ctx)
    # 4. provider delegation
    pid = res["provider"]
    prov = config.providers(paths)[pid]
    if not prov.get("delegation_authorized", False):
        _refuse(paths, "delegation_unauthorized",
                f"provider '{pid}' is not delegation_authorized (owner approval needed in config/providers.yaml)", **ctx)
    executor = prov.get("executor", "none")
    if executor not in PARSERS:
        _refuse(paths, "provider_unavailable", f"provider '{pid}' has no executor", **ctx)
    if no_tools and executor != "pi":              # never drop a restriction silently
        _refuse(paths, "no_tools_unsupported", f"a run without tools needs a Pi worker; provider '{pid}' uses {executor}", **ctx)
    # a Pi run without file access is kept out of the folder by its sandbox; every other worker gets all of it
    if (fs != "none" or executor != "pi") and (nested := _policy.nested_refusal(
            paths, cwdp, agent=agent, provider=pid, model=res.get("model"), need_write=need_write,
            sandboxed=executor == "pi")):
        _refuse(paths, "workspace_unauthorized", nested, **ctx)
    # 5. isolation
    iso = prov.get("isolation", "none")
    if ex.get("sandbox_required", True) and iso not in resolver.SANDBOXED_ISOLATION \
            and not pol["allow_unsandboxed_cloud_runs"]:
        _refuse(paths, "isolation_unavailable",
                f"provider '{pid}' isolation is '{iso}' but the run requires a sandbox; use load mode, a sandboxed "
                f"provider (pi-local, codex), or owner policy allow_unsandboxed_cloud_runs", **ctx)
    # 6. delegation depth
    raw_depth = os.environ.get("ATLAS_DELEGATION_DEPTH", "0") or "0"
    try:
        cur = max(0, int(raw_depth))   # a negative value must not buy extra depth
    except ValueError:
        _refuse(paths, "depth_exceeded", "ATLAS_DELEGATION_DEPTH is not an integer", **ctx)
    depth = cur + 1
    max_depth = min(int(ex.get("max_delegation_depth", 1)), int(pol["max_delegation_depth"]))
    if depth > max_depth:
        _refuse(paths, "depth_exceeded", f"delegation depth {depth} exceeds limit {max_depth}", **ctx)
    # 7. timeout
    limits = [int(pol["max_timeout_seconds"])]
    if ex.get("timeout_seconds"):
        limits.append(int(ex["timeout_seconds"]))
    if timeout:
        limits.append(int(timeout))
    eff_timeout = max(min(limits), 1)
    # binary / endpoint / secret preflight (no fallback)
    child_path = worker_search_path if worker_search_path is not None else os.environ.get("PATH", "/usr/bin:/bin")
    bin_ = resolver.binary_path(executor, child_path)
    if not bin_:
        _refuse(paths, "provider_unavailable", f"'{resolver.EXECUTOR_BINARIES.get(executor)}' not found on PATH", **ctx)
    extra_env: dict[str, str] = {}
    secret_values: list[str] = []
    switch = local_models.selected(prov, res["model"])
    worker_prov = prov
    if prov.get("model_switch_control"):
        worker_prov = {**prov, "models": [m for m in prov["models"] if m["id"] == res["model"]]}
    if switch:
        if not local_models.files_ready(switch):
            _refuse(paths, "provider_unavailable", "on-demand model runtime or weights unavailable", **ctx)
        worker_prov = {**worker_prov, "endpoint": switch["endpoint"]}
        if switch.get("auth_env"):
            key = secrets.token_urlsafe(32)
            switch["key"] = key
            secret_values.append(key)
            extra_env[PI_KEY_ENV] = key
        else:
            extra_env[PI_KEY_ENV] = "atlas-local"
    if executor == "pi":
        if not os.access(resolver.SANDBOX_EXEC, os.X_OK):
            _refuse(paths, "isolation_unavailable", "sandbox-exec not available", **ctx)
        if prov.get("endpoint") and not switch:
            # When the primary is intentionally unloaded, the existing slot/hold
            # reports busy instead of a misleading endpoint-down refusal.
            resource = local_resource(prov["endpoint"])
            if resource and (hold := coordination.active_hold(resource)):
                _refuse(paths, "resource_held", f"local model is reserved: {hold.get('reason') or 'held'}{_hold_note(paths, hold)}", **ctx)
            h = resolver.probe_provider(prov)
            if not h["healthy"]:
                _refuse(paths, "provider_unavailable", f"local endpoint {h['url']} is not healthy", **ctx)
        ref = prov.get("api_key_ref")
        if ref and not switch:
            key = _read_secret(paths, ref)
            extra_env[PI_KEY_ENV] = key
            secret_values.append(key)
    isolation = None
    if executor == "codex":
        from .api import AtlasError
        try:
            isolation = _codex_isolation(bin_, cwdp, {**_child_env(executor, depth, ""), "PATH": child_path})
        except AtlasError as e:
            _refuse(paths, e.code, str(e), **ctx)
    # 8. concurrency slot
    cap = min(int(ex.get("max_concurrency", 1)), int(pol["max_concurrency"]),
              prov.get("max_concurrent_runs") or (1 if prov.get("locality") == "local" else 10**6))   # a local server: one worker at a time unless configured
    try:
        slot_fh, slot_n = _acquire_worker(paths, pid, prov, cap)
    except coordination.CoordinationError as e:
        secret_values.clear()
        _refuse(paths, "resource_held" if e.code == "held" else "coordination_unavailable",
                str(e) + _hold_note(paths, getattr(e, "hold", None)), **ctx)
    if slot_fh is None:
        secret_values.clear()
        _refuse(paths, "concurrency_limit", f"all {cap} slot(s) for provider '{pid}' are busy; retry later", **ctx)
    own_lock = None
    try:
        if executor == "pi" and prov.get("endpoint") and not switch:
            h = resolver.probe_provider(prov)
            if not h["healthy"]:
                _refuse(paths, "provider_unavailable", "primary model endpoint is not healthy", **ctx)
        job_id = "j_" + secrets.token_hex(8)
        if need_write and project_lock is None:
            own_lock = project_lock = coordination.lock_project(Path(proj["root"]), label=f"job {job_id}", owner=str(paths.root))
            if own_lock is None:
                _refuse(paths, "project_busy", f"another run is writing in project '{proj['id']}' or a folder that contains it or lies inside it; retry later", **ctx)
        if client_ref is not None:
            _claim_ref(paths, client_ref, job_id)
        job_dir = paths.jobs / job_id
        (job_dir / "work").mkdir(parents=True)
        (job_dir / "tmp").mkdir()
        os.chmod(job_dir, 0o700)
        model_flag = None if res["model"] in (None, "inherit") else res["model"]
        prompt = f"{READONLY_NOTE}\n\n{task}" if not need_write else task
        kw = dict(model=model_flag, write=need_write, fs=fs, instructions=instructions, job_dir=job_dir, cwd=cwdp)
        if executor == "claude":
            argv, use_stdin = _build_claude(bin_, **kw)
        elif executor == "codex":
            kw["instructions"] = ""
            argv, use_stdin = _build_codex(bin_, isolation=isolation, **kw)
            if instructions:
                prompt = f"{instructions}\n\n---\n\n{prompt}"
        elif executor == "antigravity":
            kw["instructions"] = ""
            argv, use_stdin = _build_agy(bin_, **kw)
            if instructions:
                prompt = f"{instructions}\n\n---\n\n{prompt}"
        else:
            # Pi's --append-system-prompt also accepts a *file path*; never hand it agent text
            kw["instructions"] = ""
            agent_dir = _pi_agent_dir(paths, worker_prov, job_dir=job_dir, target_model=model_flag,
                                      max_output_tokens=max_output_tokens,
                                      reasoning_effort_override=reasoning_effort_override)
            argv, use_stdin = _build_pi(bin_, paths=paths, agent_dir=agent_dir, endpoint=worker_prov.get("endpoint"),
                                        child_path=child_path, no_tools=no_tools, **kw)
            if instructions:
                prompt = f"{instructions}\n\n---\n\n{prompt}"
            extra_env.update(PI_CODING_AGENT_DIR=str(agent_dir.resolve()), PI_OFFLINE="1",
                             PI_SKIP_VERSION_CHECK="1", PI_TELEMETRY="0", TMPDIR=str((job_dir / "tmp").resolve()))
        if not use_stdin:
            argv = argv + [prompt]
        env = _child_env(executor, depth, job_id, extra_env)
        if worker_search_path is not None:
            env["PATH"] = child_path
        shown = [f"<task: {len(prompt.encode())} bytes>" if (a == prompt and not use_stdin) else
                 f"<instructions: {len(a.encode())} bytes>" if (instructions and a == instructions) else a
                 for a in argv]
        rec = {"job_id": job_id, "status": "starting", "agent": agent, "provider": pid,
               "requested_model": res["requested_model"], "model_source": res["model_source"],
               "provider_source": res["provider_source"], "caller": res["caller"], "caller_source": res["caller_source"],
               "cwd": str(cwdp), "project": proj.get("id"), "write": need_write, "account_mode": resolver.auth_label(prov),
               "isolation": iso, "timeout_s": eff_timeout, "depth": depth, "slot": f"{pid}.{slot_n}",
               "argv": shown, "created_at": now_iso(), "notes": notes, "executor": executor,
               "worker_policy": wp, "client_ref": client_ref, "launcher_pid": os.getpid(),
               "launcher_start_time": _proc_start_time(os.getpid())}
        write_json(_job_file(paths, job_id), rec, 0o600)
        worker_cwd = job_dir / "work" if executor == "pi" and fs == "none" else cwdp
        spec = {"job_id": job_id, "argv": argv, "env": env, "cwd": str(worker_cwd), "timeout": eff_timeout,
                "authorization": authorization,
                "stdin": prompt if use_stdin else None, "executor": executor, "provider": pid,
                "requested_model": res["requested_model"], "account_mode": resolver.auth_label(prov),
                "agent": agent, "caller": res["caller"], "depth": depth, "write": need_write,
                "secret_values": secret_values,
                "model_switch": {**switch, "resource": local_resource(prov["endpoint"]), "job": job_id} if switch else None,
                "compact_bytes": int(pol["results"].get("compact_bytes", 4000)),
                "retain_raw_trace": retain_raw_trace}
        log_event(paths, "run.start", job=job_id, agent=agent, provider=pid, requested_model=res["requested_model"],
                  account_mode=resolver.auth_label(prov), caller=res["caller"], depth=depth,
                  readonly=not need_write, status="starting")
        if wait:
            fh, slot_fh = slot_fh, None
            mine, own_lock = own_lock, None
            return _public(_supervise(paths, spec, fh, mine, [x.fileno() for x in project_lock or []]))
        _spawn_supervisor(paths, spec, slot_fh, project_lock or [])
        return {"job_id": job_id, "status": "running", "provider": pid, "requested_model": res["requested_model"],
                "timeout_s": eff_timeout, "notes": notes,
                "next": f"poll with job('{job_id}'); fetch output with result(<handle>) when finished"}
    finally:
        if slot_fh is not None:
            slot_fh.close()          # supervisor (or nobody, on error) keeps/drops the lock
        for fh in own_lock or []:
            fh.close()
        secret_values.clear()


def _spawn_supervisor(paths: AtlasPaths, spec: dict, slot_fh, project_lock: list) -> None:
    job_id = spec["job_id"]
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update(ATLAS_HOME=str(paths.root), ATLAS_TARGET_HOME=str(paths.home),
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    if "ATLAS_COORDINATION_DIR" in os.environ:
        env["ATLAS_COORDINATION_DIR"] = os.environ["ATLAS_COORDINATION_DIR"]
    # A program that embeds Atlas can use a different Python environment.
    # Installed releases must launch their own interpreter and dependencies.
    release = Path(__file__).resolve().parents[2]
    executable = str(release / ".venv" / "bin" / "python") if (release / "RELEASE.json").is_file() else sys.executable
    err = open(paths.jobs / job_id / "supervisor.err", "ab")
    os.chmod(err.name, 0o600)
    try:
        sup = subprocess.Popen([executable, "-P", "-m", "atlas_core.runner", "--supervise", job_id],      # -P: nothing is imported from the working folder
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, env=env,
                               cwd=str(paths.root), start_new_session=True, close_fds=True,
                               pass_fds=(slot_fh.fileno(), *(fh.fileno() for fh in project_lock)))
    finally:
        err.close()
    _update_job(paths, job_id, supervisor_pid=sup.pid, supervisor_start_time=_proc_start_time(sup.pid))
    payload = json.dumps({**spec, "slot_fd": slot_fh.fileno(), "lock_fds": [fh.fileno() for fh in project_lock]}).encode()
    try:
        sup.stdin.write(payload)
        sup.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    threading.Thread(target=sup.wait, daemon=True).start()     # reap; never a zombie


def _supervise_main(job_id: str) -> int:
    paths = AtlasPaths.from_env()
    spec = json.loads(sys.stdin.buffer.read() or b"{}")
    if spec.get("job_id") != job_id:
        return 2
    fd = spec.pop("slot_fd", None)
    fh = os.fdopen(fd, "a+") if isinstance(fd, int) else None
    fds = spec.pop("lock_fds", [])
    _supervise(paths, spec, fh, [os.fdopen(n, "a+") for n in fds], fds)
    return 0


# ------------------------------------------------------------- job queries

def _supervised(rec: dict) -> bool:
    """Somebody is still there to enforce the timeout and record the result."""
    if rec.get("supervisor_pid"):
        return same_process(rec["supervisor_pid"], rec.get("supervisor_start_time"))
    return same_process(rec.get("launcher_pid"), rec.get("launcher_start_time"))


def _liveness(paths: AtlasPaths, rec: dict) -> dict:
    """Mark a job 'lost' if it claims to be active but no owned process remains."""
    if rec.get("status") not in ACTIVE:
        return rec
    if _supervised(rec) or same_process(rec.get("pgid"), rec.get("start_time")):
        return rec
    if "launcher_pid" not in rec and not rec.get("supervisor_pid"):      # written by an older Atlas: only age can tell
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(rec.get("created_at"))
        except (TypeError, ValueError):
            age = timedelta(days=1)
        if age < timedelta(seconds=int(rec.get("timeout_s") or 0) + 60):
            return rec
    return _close_job(paths, rec["job_id"], "lost", "lost", "no Atlas-owned process remains for this job")


def job(paths: AtlasPaths, job_id: str) -> dict:
    rec = read_json(_job_file(paths, job_id))
    if not rec:
        _fail(f"no job '{job_id}'", "not_found")
    rec = _liveness(paths, rec)
    return {**_public(rec), **({"supervised": _supervised(rec)} if rec.get("status") in ACTIVE else {})}


def list_jobs(paths: AtlasPaths, limit: int = 50) -> list[dict]:
    recs = []
    for f in paths.jobs.glob("j_*.json"):
        if JOB_RE.match(f.stem):
            r = read_json(f)
            if r:
                recs.append(r)
    recs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    # listings carry metadata only: no result text or handles;
    # outputs are fetched per job id / handle.
    return [{k: v for k, v in _public(r).items() if k not in ("argv", "result")} for r in recs[: max(int(limit), 1)]]


def cancel(paths: AtlasPaths, job_id: str) -> dict:
    """Cancel only Atlas-owned process groups: the recorded pgid's leader must
    still have the recorded start time. SIGTERM, then SIGKILL after grace."""
    f = _job_file(paths, job_id)
    rec = read_json(f)
    if not rec:
        _fail(f"no job '{job_id}'", "not_found")
    if rec.get("status") not in ACTIVE:
        return {"job_id": job_id, "cancelled": False, "status": rec.get("status"),
                "reason": f"job is already {rec.get('status')}", "killed": [], "not_cancelled": []}
    rec = _update_job(paths, job_id, cancel_requested=True, cancel_requested_at=now_iso())
    killed, refused = [], []
    targets = []
    if rec.get("pgid"):
        targets.append(("worker", rec["pgid"], rec.get("start_time")))
    for name, pgid, st in targets:
        cur = _proc_start_time(pgid)
        if cur is None:
            killed.append({"target": name, "pgid": pgid, "result": "already_gone"})
        elif not st or cur != st:
            refused.append({"target": name, "pgid": pgid,
                            "reason": "process start time does not match the record (pid reused or not owned by "
                                      "Atlas); refusing to signal it"})
        else:
            killed.append({"target": name, **_kill_group(pgid)})
    if refused:
        _update_job(paths, job_id, cancel_requested=False)
        log_event(paths, "run.cancel", job=job_id, status="refused")
        return {"job_id": job_id, "cancelled": False, "status": rec.get("status"), "killed": killed,
                "not_cancelled": refused}
    # wait briefly for the supervisor to record the outcome; finalize ourselves if nobody will
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        cur_rec = read_json(f) or {}
        if cur_rec.get("status") not in ACTIVE:
            break
        time.sleep(0.05)
    cur_rec = read_json(f) or {}
    if cur_rec.get("status") in ACTIVE:
        if not _supervised(cur_rec) and (not cur_rec.get("pgid") or not _group_alive(cur_rec["pgid"])):
            cur_rec = _close_job(paths, job_id, "cancelled", "cancelled", "cancelled; nobody was left to record a result")
    log_event(paths, "run.cancel", job=job_id, status="cancelled")
    return {"job_id": job_id, "cancelled": True, "status": cur_rec.get("status"), "killed": killed,
            "not_cancelled": []}


# --------------------------------------------------------------------- load

def _project_id_for(paths: AtlasPaths, cwd: str | os.PathLike | None) -> str | None:
    """Attribution only (never authorization): the registered project containing cwd."""
    if not cwd:
        return None
    try:
        target = canonical(cwd)
        best = None
        for entry in config.projects(paths):
            root = canonical(resolve_user_path(entry["path"], paths.home))
            if is_within(target, root) and (best is None or len(str(root)) > len(str(best[0]))):
                best = (root, entry.get("id"))
        return best[1] if best else None
    except Exception:  # attribution must never break loading
        return None


def load(paths: AtlasPaths, slug: str, caller: str | None = None, cwd: str | os.PathLike | None = None) -> dict:
    """In-session mode: hand the specialist's instructions and skill references
    to the *current* session (progressive: skill paths, not bodies).
    `caller`/`cwd` are recorded for attribution only; they grant nothing."""
    project = _project_id_for(paths, cwd)
    st = _agents.get_agent(paths, slug, with_instructions=True)
    if not st.get("invokable"):
        log_event(paths, "agent.load", agent=slug, status="refused", reason=st.get("status"),
                  caller=caller, project=project)
        _fail(f"agent '{slug}' is not invokable: {st.get('status')} ({st.get('reason')})", "not_invokable",
              agent_status=st.get("status"))
    prof = st.get("profile") or {}
    out_skills = []
    for sid in prof.get("skills") or []:
        s = _skills.get_skill(paths, sid)
        if s and s["valid"] and s["enabled"]:
            out_skills.append({"id": sid, "scope": "shared", "name": s["name"], "description": s["description"],
                               "path": str(Path(s["path"]) / "SKILL.md")})
        else:
            out_skills.append({"id": sid, "scope": "shared", "error": "missing, invalid or disabled"})
    adir = _agents.agent_dir(paths, slug)
    for sid in prof.get("private_skills") or []:
        info = _skills.check_skill_dir(adir / "skills" / sid)
        out_skills.append({"id": sid, "scope": "private", "name": info["name"], "description": info["description"],
                           "path": str(adir / "skills" / sid / "SKILL.md"),
                           **({"error": "; ".join(info["errors"])} if not info["valid"] else {})})
    perm = prof.get("permissions") or {}
    ex = prof.get("execution") or {}
    log_event(paths, "agent.load", agent=slug, version=st.get("version"), status="loaded",
              caller=caller, project=project)
    return {
        "agent": slug, "name": st.get("name"), "description": st.get("description"), "version": st.get("version"),
        "mode": "load", "note": LOAD_NOTE, "isolation": "none beyond the host session's own permissions",
        "instructions": st.get("instructions_text") or "",
        "instructions_path": str(adir / prof.get("instructions", "AGENT.md")),
        "skills": out_skills,
        "permissions": {"filesystem": perm.get("filesystem", "none"), "network": perm.get("network", "none"),
                        "project_scope": perm.get("project_scope", "invocation_authorized"),
                        "mcp_tools": [g for g in perm.get("mcp_tools") or [] if g.get("access") != "deny"],
                        "tools": [g for g in perm.get("tools") or [] if g.get("access") != "deny"],
                        "external_destinations": perm.get("external_destinations") or [],
                        "enforcement": "advisory in load mode: the host harness's permission system applies"},
        "requirements": prof.get("requirements") or [],
        "execution_for_run_mode": {"provider": ex.get("provider", "inherit"), "model": ex.get("model", "inherit"),
                                   "sandbox_required": ex.get("sandbox_required", True)},
    }


def _main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--supervise" and JOB_RE.match(argv[1]):
        return _supervise_main(argv[1])
    print("usage: python -m atlas_core.runner --supervise <job_id>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
