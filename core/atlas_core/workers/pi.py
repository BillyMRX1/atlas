"""Pi with a model on this machine: the one worker that Atlas's own kernel sandbox surrounds (sandbox/local-worker.sb)."""
from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Collection, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from .. import bubble, config, context_bundle, owned, platforms, staging, vsandbox, winfence
from ..errors import fail
from ..fence import Fence
from ..fsutil import atomic_write
from ..paths import AtlasPaths, canonical, program_root
from ..platforms import is_link
from . import HARNESSES
from .contract import EFFORTS, Adapter, Launch, Run, answer

PROVIDER_ID = "atlas-local"
KEY_ENV = HARNESSES["pi"].key_env
PROFILE = "local-worker.sb"
READ, WRITE = "read,grep,find,ls", "read,grep,find,ls,edit,write"
SEARCH = ("grep", "find")          # Pi's grep and find start programs of their own (rg, fd) and read their output
STUB = 500_000          # the real rg.exe and fd.exe have several megabytes
THINKING = frozenset({"off", "minimal", "low", "medium", "high"})


def narrow_effort(configured: str, requested: str) -> str:
    """Strictly narrow a configured reasoning effort; never widen above it."""
    if requested not in EFFORTS:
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


def models_file(prov: dict, *, target_model: str | None = None,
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
                levels["low"] = narrow_effort(levels["low"], reasoning_effort_override)
            entry["thinkingLevelMap"] = levels
        if m.get("pi_compat"):
            entry["compat"] = m["pi_compat"]
        models.append(entry)
    return {"providers": {PROVIDER_ID: {"name": "Atlas local model", "baseUrl": prov.get("endpoint") or "", "api": "openai-completions",
                                           "apiKey": f"${KEY_ENV}", "models": models}}}


def agent_dir_for(paths: AtlasPaths, prov: dict, *, job_dir: Path | None = None,
                  target_model: str | None = None, max_output_tokens: int | None = None,
                  reasoning_effort_override: str | None = None, own: bool = False) -> Path:
    """Atlas-owned Pi agent dir (state/pi-agent, or isolated job_dir/agent when narrowed per job)."""
    src = paths.providers / "pi-agent" / "settings.json"
    if not src.is_file():
        fail(f"missing Pi agent template {src}", "provider_unavailable")
    if own or max_output_tokens is not None or reasoning_effort_override is not None:
        if job_dir is None:
            fail("job_dir required for narrowed Pi model settings", "invalid")
        dst = job_dir / "agent"
        dst.mkdir(parents=True, exist_ok=True)
        os.chmod(dst, 0o700)
        models_doc = models_file(prov, target_model=target_model,
                                max_output_tokens=max_output_tokens,
                                reasoning_effort_override=reasoning_effort_override)
    else:
        dst = paths.state / "pi-agent"
        dst.mkdir(parents=True, exist_ok=True)
        os.chmod(dst, 0o700)
        models_doc = models_file(prov)
    for name, data in (("settings.json", src.read_bytes()), ("models.json", (json.dumps(models_doc, indent=2) + "\n").encode())):
        cur = (dst / name).read_bytes() if (dst / name).is_file() and not is_link(dst / name) else None
        if cur != data:
            atomic_write(dst / name, data, 0o600)
    return dst


def regex_escape(s: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", s)


def install_folder(program: Path) -> Path:
    """The folder with Pi's own code, which the worker must be able to read. For an npm install that is exactly Pi's
    package folder, never the other packages beside it; Pi's own installer uses <prefix>/install next to <prefix>/bin."""
    parts = program.parts
    if "node_modules" in parts:
        i = len(parts) - 1 - parts[::-1].index("node_modules")
        n = i + (3 if parts[i + 1].startswith("@") else 2)
        if n < len(parts):
            return Path(*parts[:n])
    return program.parent.parent / "install"


def search_programs(path: str | None) -> dict[str, Path]:
    """The programs Pi starts for grep and find: rg and fd, first in the user's own Pi folder, then in `path`, where
    fd may also be called fdfind. A key is missing when nothing was found."""
    own = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent") / "bin"
    found: dict[str, Path] = {}
    for name, names in (("rg", ("rg",)), ("fd", ("fd", "fdfind"))):
        mine = own / (name + ".exe" if platforms.WINDOWS else name)
        if mine.is_file():
            found[name] = mine.resolve()
            continue
        for alt in names:
            hit = shutil.which(alt, path=path)
            if hit is not None and (not platforms.WINDOWS or Path(hit).suffix.lower() == ".exe"):
                found[name] = Path(hit).resolve()
                break
    return found


def offer_search(agent_dir: Path, path: str | None) -> tuple[str, ...]:
    """The search programs copied into this run's agent folder, and the names of Pi's tools that will work. The agent
    folder is one the worker may write, but nothing is started from it: Atlas never runs a program there, and the
    copies live only inside the same sandbox. A file over 64 MB, or a copy that fails, counts as not found; so does a tiny one
    on Windows, where Scoop and Chocolatey put stubs into PATH that only start the real program elsewhere."""
    bin_dir = Path(agent_dir) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    programs = search_programs(path)
    offered = []
    for tool, name in (("grep", "rg"), ("find", "fd")):
        src = programs.get(name)
        if src is None:
            continue
        dst = bin_dir / (name + ".exe" if platforms.WINDOWS else name)
        try:
            if not (STUB if platforms.WINDOWS else 0) <= src.stat().st_size <= 64 * 1024 * 1024:
                continue
            shutil.copyfile(src, dst)
            dst.chmod(0o755)
        except OSError:
            dst.unlink(missing_ok=True)
            continue
        offered.append(tool)
    return tuple(offered)


def options(program_file: str, *, model, write, fs, no_tools: bool = False, thinking: str = "low",
            search: Collection[str] = SEARCH) -> list[str]:
    """Pi's own options, from the program and '-p' to the last '--'; the prompt follows as the last argument."""
    argv = [program_file, "-p", "--mode", "json", "--no-session", "--offline", "--no-extensions", "--no-skills",
            "--no-prompt-templates", "--no-themes", "--no-mcp", "--no-approve",
            "--provider", PROVIDER_ID, "--model", model, "--thinking", thinking]
    tools = [t for t in (WRITE if write else READ).split(",") if t not in SEARCH or t in search]
    argv += ["--no-tools"] if (fs == "none" or no_tools) else ["--tools", ",".join(tools)]
    return [*argv, "--"]


def build(program_file: str, *, model, write, fs, job_dir: Path, cwd, paths: AtlasPaths,
          agent_dir: Path, endpoint: str | None = None, child_path: str | None = None,
          no_tools: bool = False, thinking: str = "low", mark: str | None = None, inside: Mapping | None = None,
          context_dir: Path | None = None) -> list[str]:
    """The sandbox around Pi, and Pi's own options; the prompt follows as the last argument."""
    if thinking not in THINKING:
        fail(f"invalid thinking level: {thinking}", "invalid")
    work = Path(cwd) if write else job_dir / "work"
    prof = (paths.sandbox / PROFILE).resolve()
    if not prof.is_file():
        fail(f"sandbox profile missing: {prof}", "isolation_unavailable")
    ad = agent_dir.resolve()
    node_runtime = Path.home() / ".local" / "share" / "pi-node"
    path_node = Path(shutil.which("node", path=child_path) or "/usr/bin/node").resolve()
    project_read = Path(cwd).resolve() if fs != "none" else work.resolve()
    at = config.local_endpoint(endpoint)
    llm = f"localhost:{at[1]}" if at else "localhost:1"          # the worker reaches its model server and nothing else
    # the owner's protected paths become kernel rules too, whatever project they are nested in
    guarded = [canonical(p) for p in config.protected_paths(paths)]
    rules = prof.read_text(encoding="utf-8") + "".join(f'\n(deny file-read* file-read-data file-write* (subpath (param "GUARD{i}")))' for i in range(len(guarded)))
    closed, read_only = ((inside or {}).get(k, ()) for k in ("closed", "read_only"))
    rules += "".join(f'\n(deny file-read* file-read-data file-write* (subpath (param "CLOSED{i}")))' for i in range(len(closed)))
    rules += "".join(f'\n(deny file-write* (subpath (param "READONLY{i}")))' for i in range(len(read_only)))
    mark = mark or owned.new_mark("run")
    rules += '\n(deny mach-lookup (global-name (param "MARK")))'          # no such service exists: it only names this run's processes
    program = program_root(paths)
    held = vsandbox.folders_between(work, [*guarded, *closed, *read_only, paths.root, program])       # renaming one would move a closed folder out of its rule
    rules += "".join(f'\n(deny file-write-unlink (literal (param "HELD{i}")))' for i in range(len(held)))
    guard_params = [x for i, g in enumerate(guarded) for x in ("-D", f"GUARD{i}={g}")]
    guard_params += [x for name, folders in (("HELD", held), ("CLOSED", closed), ("READONLY", read_only)) for i, h in enumerate(folders) for x in ("-D", f"{name}{i}={h}")]
    guard_params += ["-D", f"MARK={mark}"]
    if context_dir is not None:
        # Seatbelt last-match-wins: appended AFTER local-worker.sb's JOB_DIR allow rule.
        rules += (
            '\n(allow file-read* file-read-data (subpath (param "CONTEXT_DIR")))'
            '\n(deny file-write* (subpath (param "CONTEXT_DIR")))'
            '\n(deny process-exec* (subpath (param "CONTEXT_DIR")))'
        )
        guard_params += ["-D", f"CONTEXT_DIR={Path(context_dir).resolve()}"]
    argv = [platforms.SANDBOX_EXEC, "-p", rules,
            "-D", f"HOME={Path.home().resolve()}", "-D", f"WORK_DIR={work.resolve()}",
            "-D", f"PROJECT_READ={project_read}", "-D", f"PI_BIN={Path(program_file).resolve()}",
            "-D", f"PI_INSTALL={install_folder(Path(program_file).resolve())}", "-D", f"PI_NODE={node_runtime.resolve()}",
            "-D", f"PATH_NODE={path_node}",
            "-D", f"JOB_DIR={job_dir.resolve()}", "-D", f"AGENT_DIR={ad}",
            "-D", f"AGENT_DIR_RE={regex_escape(str(ad))}", "-D", f"ATLAS_ROOT={paths.root.resolve()}",
            "-D", f"ATLAS_SOURCE={program}", "-D", f"WORK_DIR_RE={regex_escape(str(work.resolve()))}", "-D", f"LLM={llm}", *guard_params,
            ]
    return [*argv, *options(program_file, model=model, write=write, fs=fs, no_tools=no_tools, thinking=thinking)]


def script_of(program: Path, search_path: str | None = None) -> list[Path]:
    """What npm's start file runs: for a `.cmd` shim, the node and the script its text names beside it; for any
    other file, the file itself. A shim that names no script, or no node to run it, is a refusal."""
    if program.suffix.lower() != ".cmd":
        return [program]
    try:
        text = program.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        fail(f"the start file could not be read: {e.strerror}: {e.filename}", "provider_unavailable")
    found = re.search(r"%~?dp0%?[\\/](node_modules[^\"'\r\n]*\.js)", text)
    if found is None:
        fail(f"the start file {program} names no script of its own install", "provider_unavailable")
    script = program.parent / found.group(1).replace("\\", "/")
    node = program.parent / "node.exe"
    if not node.exists():
        which = shutil.which("node", path=search_path)
        if which is None:
            fail(f"no node to run the start file {program}", "provider_unavailable")
        node = Path(which)
    return [node, script]


def endpoint_with_port(endpoint: object, port: int) -> str:
    """The provider's endpoint with its port replaced: the address a confined worker uses to reach its model
    server through the port the box listens on."""
    u = urlsplit(endpoint if isinstance(endpoint, str) else "")
    host = u.hostname or "127.0.0.1"
    netloc = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return u._replace(netloc=netloc).geturl()


def _fence(run: Run, agent_dir: Path, read: list[Path], *, always_stage: bool) -> tuple[Fence, Path | None]:
    """What both confined systems share: the folders the worker writes, the closed and read-only ones, and the
    staged copy of the project. `always_stage`: a reading worker gets a copy as well; then the project is shown
    but not written, and no manifest is given back, so nothing is brought into the project."""
    job_dir = run.job_dir
    if run.context_dir is not None:
        read.append(canonical(run.context_dir))
    write = [(job_dir / "work").resolve(), (job_dir / "tmp").resolve(), Path(agent_dir).resolve()]
    closed = [canonical(p) for p in config.protected_paths(run.paths)]
    read_only: list[Path] = []
    project = canonical(run.cwd) if run.filesystem != "none" else None
    manifest = None
    shown_as: dict[Path, Path] = {}
    writable_views: frozenset[Path] = frozenset()
    if project is not None:
        closed += [canonical(p) for p in (run.closed_inside.get("closed") or ())]
        read_only = [canonical(p) for p in (run.closed_inside.get("read_only") or ())]
        if not run.write and not always_stage:
            read.append(project)
        else:
            stage = job_dir / "stage"
            stage.mkdir(mode=0o700)
            copy = stage / "project"
            manifest = job_dir / "stage.json"          # in job_dir, among no folders the worker sees
            copied = False
            try:
                staging.make(project, copy, manifest, closed=closed, read_only=read_only)
                copied = True
            except owned.SandboxUnavailable as e:
                fail(str(e), "isolation_unavailable")
            except OSError as e:
                fail(f"the project could not be copied: {e.strerror}: {e.filename}", "isolation_unavailable")
            finally:
                if not copied:                         # never a half made stage folder
                    vsandbox.remove_tree(stage)
            shown_as = {project: copy.resolve()}
            if not run.write:                          # always_stage: a reading worker changes nothing
                manifest = None
            else:
                writable_views = frozenset({project})

    def once(items: list[Path]) -> tuple[Path, ...]:
        return tuple(dict.fromkeys(items))

    at = config.local_endpoint(run.provider.get("endpoint"))
    keep = Fence(mark=run.mark or owned.new_mark("run"),
                 cwd=(project if project is not None else job_dir / "work").resolve(),
                 read=once(read), write=once(write), shown_as=shown_as, writable_views=writable_views,
                 closed=once(closed), read_only=once(read_only), model_port=at[1] if at else None)
    return keep, manifest


def fenced(run: Run, agent_dir: Path) -> tuple[list[str], Path | None]:
    """The bubblewrap command around Pi on Linux, and the manifest of the staged copy (None when there is no project
    to stage). A writing worker changes a copy of the project; the engine brings the allowed changes back once the
    worker has ended. Nothing here follows a link in the stage."""
    program = Path(run.program).resolve()
    read: list[Path] = [program]
    install = install_folder(program)
    if install.is_dir():
        read.append(install.resolve())
    node = shutil.which("node", path=run.env.get("PATH"))
    if node:
        read += [Path(node), Path(node).resolve()]
    keep, manifest = _fence(run, agent_dir, read, always_stage=False)
    search = () if (run.no_tools or run.filesystem == "none") else offer_search(agent_dir, run.env.get("PATH"))
    try:
        argv = bubble.command(keep, options(str(program), model=run.model, write=run.write,
                                            fs=run.filesystem, no_tools=run.no_tools, search=search))
    except owned.SandboxUnavailable as e:
        if manifest is not None:
            vsandbox.remove_tree(run.job_dir / "stage")
        fail(str(e), "isolation_unavailable")
    return argv, manifest


def boxed(run: Run, agent_dir: Path, *, inside: int | None = None) -> tuple[winfence.Boxed, Path | None, str]:
    """The Windows box around Pi: the command the launcher runs, its environment translated to the places the
    worker sees, and the prompt with the project's place replaced by its copy's. A refusal leaves no stage.
    `inside` is the port the box listens on for the model; `launch` picks it before it writes the agent folder,
    so the agent's endpoint and the box name the same port."""
    program = Path(run.program)
    start = script_of(program, run.env.get("PATH"))
    read = [install_folder(start[1]).resolve(), start[0]] if len(start) > 1 else [program]
    if len(start) > 1:
        names = Path(agent_dir).resolve() / "node-first.cjs"
        names.write_text(vsandbox.NODE_FIRST, encoding="utf-8")
        start[1:1] = ["--preserve-symlinks", "--preserve-symlinks-main", "--require", names]
    keep, manifest = _fence(run, agent_dir, read, always_stage=True)
    at = config.local_endpoint(run.provider.get("endpoint"))
    if inside is None:
        inside = winfence.free_port() if at else None
    env = {"PI_CODING_AGENT_DIR": str(Path(agent_dir).resolve()), "PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1",
           "PI_TELEMETRY": "0", "TMPDIR": str((run.job_dir / "tmp").resolve())}
    search = () if (run.no_tools or run.filesystem == "none") else offer_search(agent_dir, run.env.get("PATH"))
    try:
        box = winfence.prepare(keep, [*map(str, start),
                                      *options(str(program), model=run.model, write=run.write,
                                                fs=run.filesystem, no_tools=run.no_tools, search=search)[1:]],
                               env, run.job_dir, inside_port=inside)
    except owned.SandboxUnavailable as e:
        if (run.job_dir / "stage").exists():
            vsandbox.remove_tree(run.job_dir / "stage")
        fail(str(e), "isolation_unavailable")
    prompt = run.prompt()
    for seen in sorted(box.places, key=len, reverse=True):       # the task names files where the user has them; the worker sees copies
        prompt = prompt.replace(seen, box.places[seen])
    return box, manifest, prompt


def parse(stdout: str, *, context_dir: Path | None = None, worker_cwd: Path | None = None) -> dict:
    """`ended`: Pi said that the run is over. `damaged`: the newest assistant message could not be read."""
    text, model, err, parsed, stop, last, ended, damaged = None, None, None, False, None, None, False, False
    image_reads, context_reads, read_calls = set(), set(), {}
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
            if isinstance(tool_id, str) and tool_id in read_calls:
                raw_path = read_calls[tool_id]
                if context_dir is not None:
                    if rel := context_bundle.resolve_context_read(context_dir, raw_path, cwd=worker_cwd):
                        context_reads.add(rel)
                if (isinstance(result, dict) and isinstance(result.get("content"), list)
                        and any(isinstance(c, dict) and c.get("type") == "image" and c.get("data")
                                for c in result["content"])):
                    image_reads.add(raw_path)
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
            "error": err, "parsed": parsed, "image_reads": sorted(image_reads), "context_reads": sorted(context_reads)}


class Pi(Adapter):
    def launch(self, run: Run) -> Launch:
        # `--append-system-prompt` also accepts a file path, so agent text never goes there: it stands before the task
        mechanism = platforms.sandbox()["mechanism"]
        inside, provider, port = mechanism in ("bubblewrap", "AppContainer"), dict(run.provider), None
        if mechanism == "AppContainer" and config.local_endpoint(provider.get("endpoint")):
            port = winfence.free_port()          # a container has no network of its own: inside, the model has another number
            provider["endpoint"] = endpoint_with_port(provider["endpoint"], port)
        folder = agent_dir_for(run.paths, provider, job_dir=run.job_dir, target_model=run.model, own=inside,
                               max_output_tokens=run.max_output_tokens, reasoning_effort_override=run.effort)
        if mechanism == "AppContainer":
            box, stage, prompt = boxed(run, folder, inside=port)
            return Launch(box.argv, prompt, stdin=True, stage=stage, cwd=Path(box.cwd), env=box.env)       # stdin: a command line there holds 32767 characters
        if inside:
            argv, stage = fenced(run, folder)
        else:
            stage = None
            argv = build(run.program, model=run.model, write=run.write, fs=run.filesystem, job_dir=run.job_dir, cwd=run.cwd, paths=run.paths,
                         agent_dir=folder, endpoint=run.provider.get("endpoint"), child_path=run.env.get("PATH"), no_tools=run.no_tools,
                         mark=run.mark, inside=run.closed_inside, context_dir=run.context_dir)
        return Launch(argv, run.prompt(), stdin=False, stage=stage,
                      env={"PI_CODING_AGENT_DIR": str(folder.resolve()), "PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1", "PI_TELEMETRY": "0",
                           "TMPDIR": str((run.job_dir / "tmp").resolve())})

    def parse(self, stdout: str, *, context_dir: Path | None = None, cwd: Path | None = None) -> dict:
        return parse(stdout, context_dir=context_dir, worker_cwd=cwd)

    def unfinished(self, parsed: dict, still_open: bool) -> str | None:
        """Pi reports the end of a run, so an open pipe afterwards proves nothing against the answer."""
        if parsed.get("damaged"):
            return "the worker's last message arrived damaged"
        if parsed.get("stop") in ("toolUse", "aborted"):
            return f"the worker stopped before its final answer (its last message ended with '{parsed['stop']}')"
        if parsed.get("stop") == "length":
            return "the final answer was cut off by the model's output limit"
        if not parsed.get("ended"):
            return "the worker's output stopped before it reported the end of the run"
        return None


ADAPTER = Pi()
