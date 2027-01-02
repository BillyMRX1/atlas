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

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

from . import agents as _agents
from . import contribution, coordination, local_models, owned
from .errors import AtlasError, fail as _fail
from .capture import GAP, Capture
from . import config
from . import policy as _policy
from . import resolver
from . import delivery, dependencies, restrictions, context_bundle, staging, vsandbox, workers
from .workers import contract as _contract
from . import skills as _skills
from .events import log_event, now_iso
from .fsutil import atomic_write, digest_path, file_lock, read_json, write_json
from .paths import AtlasPaths, canonical, is_within, resolve_user_path
from .redact import redact_log, redact_values
from . import job_states, platforms
from .job_states import ACTIVE
from .platforms import is_link

list_models = resolver.list_models

JOB_RE = re.compile(r"^j_[0-9a-f]{16}$")
CLIENT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
HANDLE_RE = re.compile(r"^r_[0-9a-f]{32}$")
PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
MAX_TASK_BYTES = 200_000
MAX_RESULT_READ = 200_000
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL", "TMPDIR", "TZ") + (
    ("SystemRoot", "ComSpec", "PATHEXT", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP") if platforms.WINDOWS else ())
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


# ------------------------------------------------------------------ helpers


def resolve(paths: AtlasPaths, agent: str | None = None, provider: str | None = None, model: str | None = None,
            caller: str | None = None, mode: str = "run", cwd: str | None = None,
            worker_policy: dict | None = None) -> dict:
    return resolver.resolve(paths, agent=agent, provider=provider, model=model, caller=caller, mode=mode,
                            cwd=cwd, worker_policy=worker_policy)


def _job_file(paths: AtlasPaths, job_id: str) -> Path:
    if not isinstance(job_id, str) or not JOB_RE.match(job_id):
        _fail("invalid job id", "invalid_job_id")
    return paths.jobs / f"{job_id}.json"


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
        fd = platforms.open_nofollow(d / ref, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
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
        job_id = (paths.jobs / "refs" / client_ref).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not JOB_RE.match(job_id) or not _job_file(paths, job_id).is_file():
        return None
    return job(paths, job_id)


def _acquire_slot(paths: AtlasPaths, provider: str, cap: int):
    if not PROVIDER_ID_RE.match(provider):
        _fail("invalid provider id", "invalid")
    d = paths.jobs / "slots"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    for n in range(max(cap, 0)):
        fh = open(d / f"{provider}.{n}", "a+", encoding="utf-8", newline="\n")
        try:
            platforms.lock(fh, blocking=False)
            return fh, n
        except BlockingIOError:
            fh.close()
    return None, None


def _finish_switch(prov: dict, resource: str, patient: bool = True) -> None:
    """An on-demand model whose job died may have left its hold. Finish that switch if it is safe; otherwise nothing changes.
    A restoration that already failed is not repeated by itself: that is for `atlas resources recover`. Starting the
    main server can take minutes, so only a caller that is `patient` does it."""
    hold = coordination.active_hold(resource)
    try:
        local_models.recover(prov, resource, start=patient and (hold or {}).get("phase") != "failed")
    except (local_models.SwitchError, coordination.CoordinationError, OSError):
        pass


def queue_rule(paths: AtlasPaths, caller: str | None) -> dict:
    """How long this caller waits for a local model, and how urgent it is, from the home's policy."""
    rules = config.policy(paths).get("queue") or {}
    return {"wait_seconds": 0, "priority": "normal", **(rules.get("default") or {}), **((rules.get("callers") or {}).get(caller or "") or {})}


def _acquire_worker(paths: AtlasPaths, pid: str, prov: dict, cap: int, *, seconds: float = 0, priority: str = "normal",
                    project: str = "", cancelled=lambda: False):
    """A slot for this run. A model server is shared by all homes of this user, so its slot lives in the
    machine-wide coordination folder; everything else is limited per home. Raises coordination.Held."""
    resource = coordination.local_resource(prov.get("endpoint")) if prov.get("locality") == "local" else None
    if resource is None:
        return _acquire_slot(paths, pid, cap)
    fh = coordination.wait(resource, seconds=seconds, slots=cap, priority=priority, label=f"run via {pid}", owner=str(paths.root),
                           project=project, cancelled=cancelled, on_switch=lambda: _finish_switch(prov, resource, patient=seconds >= 60)) if cap > 0 else None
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
    if (hold or {}).get("phase") == "failed":
        return (f"; job {by} has ended ({status}) and the main model could not be started again: look for the cause, "
                f"then run `{paths.command(f'resources recover {resource}')}`")
    return (f"; job {by} has ended ({status}) in the middle of a model switch. A run with `--queue 60` or more repairs it, "
            f"or `{paths.command(f'resources recover {resource}')}`")


def _release_slot(fh) -> None:
    if fh is None:
        return
    try:
        platforms.unlock(fh)
    finally:
        fh.close()


def _read_secret(paths: AtlasPaths, ref: str) -> str:
    """Resolve a secret reference. The value is returned to the caller only."""
    kind, _, rest = (ref or "").partition(":")
    if kind == "file":
        p = resolve_user_path(rest, paths.home)
        try:
            val = p.read_text(encoding="utf-8").strip()
        except OSError as e:
            _fail(f"secret reference unreadable ({kind}:{rest}): {e.__class__.__name__}", "secret_unavailable")
    elif kind == "env":
        val = os.environ.get(rest, "")
    elif kind == "keychain":
        try:
            r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", rest, "-w"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, encoding="utf-8")
        except (OSError, subprocess.SubprocessError) as e:
            _fail(f"secret reference unreadable ({kind}:{rest}): {e.__class__.__name__}", "secret_unavailable")
        val = r.stdout.strip() if r.returncode == 0 else ""
    else:
        _fail(f"unsupported secret reference kind '{kind}' (supported: file:, env:, keychain:)", "secret_unavailable")
    if not val:
        _fail(f"secret reference {kind}:{rest} is empty", "secret_unavailable")
    return val


def _child_env(executor: str, depth: int, job_id: str, extra: dict | None = None) -> dict:
    env = {k: os.environ[k] for k in ENV_KEEP + workers.facts(executor).env_keep if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["ATLAS_DELEGATION_DEPTH"] = str(depth)
    env["ATLAS_JOB_ID"] = job_id
    env.update(extra or {})
    return env


# ------------------------------------------------------------- argv builders


# ------------------------------------------------------------- output parsing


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

def _unfinished(worker: _contract.Adapter, parsed: dict, log: str, output: dict) -> str | None:
    """Why there is no proof that this is the worker's final answer, else None."""
    if gap := output.get("missing_bytes"):          # the answer counts only if it is in the end that was kept
        end = worker.parse(log.rsplit(GAP % gap, 1)[-1])
        if not end.get("text") and not (end.get("ended") and end.get("stop")):
            return "the worker wrote more than Atlas keeps, and its final answer is not in the part that was kept"
    return worker.unfinished(parsed, bool(output.get("still_open")))


def _retention(paths: AtlasPaths) -> timedelta:
    return timedelta(hours=int(config.policy(paths)["results"].get("retention_hours", 72)))


def _store_result(paths: AtlasPaths, job_id: str, text: str, stdout: str, stderr: str) -> tuple[str, dict]:
    paths.results.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.results, 0o700)
    handle = "r_" + secrets.token_hex(16)
    created = datetime.now(timezone.utc)
    meta = {"handle": handle, "job_id": job_id, "created_at": created.isoformat(timespec="seconds"),
            "expires_at": (created + _retention(paths)).isoformat(timespec="seconds"),
            "bytes": len(text.encode())}
    atomic_write(paths.results / f"{handle}.txt", text, 0o600)
    atomic_write(paths.results / f"{handle}.stdout.txt", stdout, 0o600)
    atomic_write(paths.results / f"{handle}.stderr.txt", stderr[-65536:], 0o600)
    write_json(paths.results / f"{handle}.json", meta, 0o600)
    return handle, meta


def _expired(meta: dict, *, malformed: bool = True) -> bool:
    try:
        return datetime.fromisoformat(meta["expires_at"]) <= datetime.now(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return malformed


def _closed_long_ago(paths: AtlasPaths, rec: dict) -> bool:
    """A job that was closed for a dead supervisor stored no result, and so has no end of retention of its own."""
    try:
        return datetime.fromisoformat(rec["ended_at"]) + _retention(paths) <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def _delete_result(paths: AtlasPaths, handle: str) -> None:
    for suffix in (".txt", ".stdout.txt", ".stderr.txt", ".json"):
        try:
            (paths.results / f"{handle}{suffix}").unlink()
        except FileNotFoundError:
            pass


def prune_results(paths: AtlasPaths) -> int:
    n = 0
    # Only immutable terminal records with an expired retention window qualify.
    for bundle in paths.jobs.glob("j_*/context"):
        path = bundle.parent.with_suffix(".json")
        if not JOB_RE.fullmatch(path.stem) or is_link(path):
            continue
        rec = read_json(path, {}) or {}
        if rec.get("job_id") != path.stem or rec.get("status") not in job_states.ENDED or not rec.get("ended_at"):
            continue
        if _expired(rec, malformed=False) if "expires_at" in rec else _closed_long_ago(paths, rec):
            try:
                context_bundle.cleanup(paths.jobs / path.stem)
            except (OSError, ValueError):
                log_event(paths, "context.cleanup_failed", job=path.stem)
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
    proc = keeper = None
    lease = None
    left = {"ended": 0, "gone": True}

    def sweep() -> None:
        """End everything the worker started, wherever it went, before the result counts and the locks are free."""
        nonlocal keeper, left
        if keeper is not None:
            said, keeper = keeper.end(), None
            if said is None and spec.get("mark"):        # somebody ended the keeper
                n, gone = owned.Marked(spec["mark"]).kill()
                said = {"ended": n, "gone": gone}
            left = said or {"ended": 0, "gone": True, "unknown": True}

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
        fin = _finish(paths, spec, left=left, **kwargs)
        if spec.get("continuity_auto"):
            try:
                from . import continuity_tasks
                continuity_tasks.record_run(paths, spec.get("project_cwd"), fin)
            except ImportError:         # the run is stored already; only its entry in the plan is missing
                log_event(paths, "continuity.unavailable", job=fin.get("job_id"))
        if left["gone"]:                # after the result is stored: Pi alone is 17,000 files, seconds to delete
            _drop_programs(paths, job_id)
        return fin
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
            keeper = owned.Keeper(mark=spec.get("mark"), harness=spec.get("harness"), jobs=paths.jobs, job=job_id,
                                  fds=[*lock_fds, *([slot_fh.fileno()] if slot_fh is not None else [])])
            _update_job(paths, job_id, keeper_pid=keeper.proc.pid, keeper_start_time=owned.process_started(keeper.proc.pid))
            proc = subprocess.Popen(spec["argv"], cwd=spec["cwd"], env=owned.watched(spec["env"]),
                                    stdin=subprocess.PIPE if spec.get("stdin") is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    close_fds=True,
                                    **platforms.passed(lock_fds), **platforms.apart())      # the project stays locked while the worker can write
        except OSError as e:
            sweep()
            return finish(rc=None, stdout="", stderr=f"spawn failed: {e.__class__.__name__}",
                           timed_out=False, duration=time.monotonic() - t0, spawn_error=True)
        started = owned.process_started(proc.pid)
        keeper.watch(proc.pid, started)
        cur_rec = read_json(_job_file(paths, job_id), {}) or {}
        disp = {"delivery": {**cur_rec["delivery"], "stage": "dispatched", "dispatched": True, "received": None}} if isinstance(cur_rec.get("delivery"), dict) else {}
        _update_job(paths, job_id, status="running", pid=proc.pid, pgid=proc.pid, start_time=started, started_at=now_iso(), **disp)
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
            owned.kill_group(proc.pid, reap=proc.poll, mark=spec.get("mark"))
        try:
            rc = proc.wait(timeout=max(0.01, spec["timeout"] - (time.monotonic()-t0)) if lease else spec["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
            owned.kill_group(proc.pid, reap=proc.poll, mark=spec.get("mark"))
            rc = proc.wait()
        # sweep: leftover members of the (Atlas-owned) group, e.g. backgrounded grandchildren
        if owned.group_alive(proc.pid):
            owned.signal_group(proc.pid, owned.KILL)
        sweep()
        for t in threads:
            t.join(timeout=5)
        return finish(rc=rc, stdout=out.close().log(), stderr=err.close().log(), timed_out=timed_out,
                       duration=time.monotonic() - t0, output={**out.report(), **({"still_open": True} if threads[0].is_alive() else {})})
    except BaseException as e:            # never leave a worker running unwatched, or a job that claims to be active
        if proc is not None and proc.poll() is None:
            owned.kill_group(proc.pid, reap=proc.poll, mark=spec.get("mark"))
        sweep()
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
    finished = False
    with file_lock(paths.jobs / ".lock"):
        f = _job_file(paths, job_id)
        rec = read_json(f, {}) or {}
        if rec.get("status") in ACTIVE:
            changes = paths.jobs / job_id / "stage" / "project"
            if changes.exists():
                error = f"{error}; its changes are in {changes}, and some of them may already be in the project"
            rec.update(status=status, error_category=category, error=error, ended_at=now_iso())
            write_json(f, rec, 0o600)
            finished = True
    if finished:
        _drop_programs(paths, job_id)
    if finished and rec.get("project"):
        # Telemetry: cancellations finalized here (no supervisor left) and supervision failures
        # are recorded too. The ledger dedupes on (attempt_id, job_id), so a result recorded
        # by the supervisor moments later can never double-count.
        try:
            contribution.observe(paths.state, rec)
        except (OSError, ValueError):
            log_event(paths, "contribution.unavailable", job=job_id)
    return rec


def _drop_programs(paths: AtlasPaths, job_id: str) -> None:
    """On Windows every run gets copies of its programs (Python, Node, Pi): hundreds of megabytes that nobody reads after it."""
    box = paths.jobs / job_id / "box"
    if box.is_dir() and not platforms.is_link(box):
        vsandbox.remove_tree(box)


def _bring_back(spec: dict, *, clean: bool, gone: bool) -> tuple[str | None, str | None, list[str]]:
    """(category, error, notes) once the worker has ended: what the staged copy's changes mean for the project.
    The project is still locked when this runs."""
    stage = spec.get("stage")
    if not stage:
        return (None, None, [])
    folder = Path(stage).parent / "stage"
    copy = folder / "project"
    if not gone:
        return (None, None, [f"the changes were not brought into the project, because processes may still be running; they are in {copy}"])
    if not clean:
        return (None, None, [f"the worker did not finish, so its changes were not brought into the project; they are in {copy}"])
    try:
        r = staging.apply(Path(stage))
    except OSError as e:
        name = e.filename2 or e.filename            # replacing a file names the new one first, then the one of the project
        return ("workspace_conflict", f"the worker's changes could not all be brought into the project: {name or 'a file'}: {e.strerror or e.__class__.__name__}"
                f"{' (is it open in another program?)' if platforms.WINDOWS and isinstance(e, PermissionError) else ''}; "
                f"some of them may already be there, all of them are in {copy}", [])
    except ValueError as e:
        return ("workspace_conflict", f"the worker's changes could not be brought into the project: {e.__class__.__name__}; they are in {copy}", [])
    notes: list[str] = []
    if r["refused"]:
        notes.append(f"{len(r['refused'])} change(s) were not brought into the project: "
                     + "; ".join(f"{item['path']} ({item['why']})" for item in r["refused"][:5]))
    if r["conflicts"]:
        return ("workspace_conflict",
                f"{', '.join(r['conflicts'][:5])} changed in the project while the worker ran; "
                f"the project keeps its version, the worker's is in {copy}", notes)
    vsandbox.remove_tree(folder)
    Path(stage).unlink(missing_ok=True)
    return (None, None, notes)


def _finish(paths: AtlasPaths, spec: dict, *, rc, stdout: str, stderr: str, timed_out: bool, duration: float,
            spawn_error: bool = False, error_category: str | None = None, output: dict | None = None, left: dict | None = None) -> dict:
    job_id = spec["job_id"]
    sv = spec.get("secret_values") or []
    stdout_r = redact_log(stdout, sv)
    stderr_r = redact_values(stderr, sv)
    ctx_dir_raw = spec.get("context_dir")
    ctx_dir_path = Path(ctx_dir_raw) if ctx_dir_raw else None
    worker = workers.adapter(spec["executor"])
    parsed = worker.parse(stdout, context_dir=ctx_dir_path, cwd=Path(spec["cwd"]))          # read first, mask what was read
    for k in ("text", "error", "observed_model"):
        if isinstance(parsed.get(k), str):
            parsed[k] = redact_values(parsed[k], sv)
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
    if n := (left or {}).get("ended"):
        notes.append(f"the worker left {n} process(es) behind; Atlas ended them")
    if (left or {}).get("spared"):
        notes.append("a background service of the harness was left running; it may serve other sessions")
    if (left or {}).get("unknown"):
        notes.append("processes the worker may have detached could not be looked for")
    if not (left or {"gone": True})["gone"]:
        category, parsed["error"] = "cleanup_failed", "processes of this worker may still be running and changing files"
    back, back_error, back_notes = _bring_back(
        spec, clean=rc == 0 and not timed_out and not cancelled and error_category is None and not spawn_error,
        gone=(left or {"gone": True})["gone"])
    notes.extend(back_notes)
    if back and category in (None, "no_output"):
        category, parsed["error"] = back, back_error
    if category in (None, "no_output"):
        if why := _unfinished(worker, parsed, stdout, output or {}):
            category, parsed["error"] = "incomplete_output", why
        elif parsed.get("empty"):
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
    else:
        why = (parsed.get("parsed") and worker.omits_model) or ""
        verification = (f"unverified ({why + '; ' if why else ''}requested {spec['requested_model']})" if spec["requested_model"] != "inherit"
                        else f"unverified (inherited: {why or 'harness default model'})")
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
    deliv_update = {}
    if isinstance(rec0.get("delivery"), dict) and ctx_dir_path is not None:
        observed_reads = set(parsed.get("context_reads") or ())
        new_parts = []
        for part in rec0["delivery"].get("parts") or []:
            pp = part.get("progressive_path")
            if pp and pp in observed_reads:
                new_parts.append({**part, "availability": "retrieved", "state": "retrieved",
                                  "read_evidence": {"observed": True, "source": f"{spec['executor']}_read_tool"}})
            else:
                new_parts.append(part)
        deliv_update["delivery"] = {**rec0["delivery"], "parts": new_parts, "context_reads": sorted(observed_reads)}
    rec = _update_job(paths, job_id, status=status, ended_at=now_iso(), duration_s=round(duration, 2),
                      visual_image_read=visual_image_read,
                      exit_code=rc, error_category=category, error=err_msg, observed_model=observed,
                      model_verification=verification, handle=handle, result_bytes=len(raw),
                      compact=compact, truncated=len(raw) > cb, expires_at=meta["expires_at"], notes=notes, output=output,
                      **deliv_update)
    if rec.get("project"):
        try:
            contribution.observe(paths.state, rec)
        except (OSError, ValueError):
            log_event(paths, "contribution.unavailable", job=job_id)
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
            "ended_at", "duration_s", "queued_s", "exit_code", "error_category", "error", "notes", "depth", "pid", "pgid",
            "cancel_requested", "argv", "worker_policy", "client_ref", "output", "delivery", "restrictions", "compact")
    out = {k: rec.get(k) for k in keys if k in rec}
    if rec.get("handle"):
        out["result"] = {"compact": rec.get("compact", ""), "handle": rec["handle"], "truncated": rec.get("truncated"),
                         "bytes": rec.get("result_bytes"), "expires_at": rec.get("expires_at")}
    return out


def _is_local(paths: AtlasPaths, provider: str | None) -> bool | None:
    """Where a provider's model runs, by its own settings: anybody may add local entries under names of their own."""
    try:
        locality = config.providers(paths).get(provider or "", {}).get("locality")
    except (config.ConfigError, OSError):
        return None
    return {"local": True, "cloud": False}.get(locality)


def _refuse(paths: AtlasPaths, code: str, message: str, **ctx: Any) -> NoReturn:
    log_event(paths, "run.refused", status="refused", code=code,
              **{k: v for k, v in ctx.items() if k in ("agent", "provider", "caller", "requested_model", "delivery")})
    # Telemetry: a refused launch of a REGISTERED contribution task is a blocked launch attempt.
    # Refusals that cannot be bound to a project+task stay in the runner log only (honesty over completeness).
    project = ctx.pop("_contribution_project", None)
    assignment = ctx.pop("_contribution_assignment", None)
    attribution = ctx.pop("_contribution_attribution", None) or {}
    if project and assignment:
        try:
            contribution.append_event(paths.state, project, {
                "event_type": "attempt_recorded",
                "task_id": assignment, **attribution,
                "job_id": f"refused_{code}_{secrets.token_hex(4)}",
                "attempt_id": f"refused_{code}_{secrets.token_hex(4)}",
                "parent_attempt_id": attribution.get("parent_attempt_id"),
                "provider": ctx.get("provider"),
                "local": _is_local(paths, ctx.get("provider")),
                "process_status": "blocked",
                "failure_category": code,
            })
        except (OSError, ValueError):
            log_event(paths, "contribution.unavailable", code=code)
    _fail(message, code, **ctx)


def _capabilities(profile: dict, prov: dict, model: str | None, *, fs: str, write: bool, no_tools: bool) -> dict:
    """What is known about the agent's `requirements` for this run; the resolver has already refused a known lack."""
    m = config.find_model(prov, model or "")
    out = {}
    for name in profile.get("requirements") or []:
        if name in resolver.CAPABILITY_FREE:
            ok = write if name == "filesystem_write" else fs != "none" and not no_tools
            out[name] = ("available", "") if ok else ("unsupported", "not allowed in this run")
        elif name == "local_only" or m is not None:
            out[name] = ("available", "")
        else:
            out[name] = ("unverified", "Atlas does not know this model")
    return out


def deliver(paths: AtlasPaths, agent: str, profile: dict, role: str, prov: dict | None, pid: str | None, limits: dict,
            select: list[str] | None, capabilities: dict | None, *, progressive: bool = False) -> dict:
    """The agent's skills and references as text for this provider, and the report of what does not arrive. Without a
    provider the report is only a preview for the owner."""
    registry = config.mcp_registry(paths)

    def registered(tool: str) -> bool:
        server, _, name = tool.partition(".")
        entry = registry.get(server) or {}
        return bool(entry) and entry.get("enabled", True) and (name == "*" or not entry.get("tools") or name in entry["tools"])
    rec, rows = _agents.lifecycle(paths, agent), {s["id"]: s for s in _skills.list_skills(paths)}
    return delivery.collect(profile, _agents.agent_dir(paths, agent), lambda sid: dependencies.approved(paths, rec, rows.get(sid)), role=role,
                            select=select, max_bytes=int(limits["max_bytes"]), registered=registered, capabilities=capabilities,
                            private_ok=prov is None or prov.get("locality") == "local" or pid in limits["private_to_providers"],
                            progressive=progressive)


def _reach_model(paths: AtlasPaths, prov: dict, model: str | None, harness: workers.Harness, ctx: dict) -> tuple[dict, dict | None, dict[str, str], list[str]]:
    """Can the model server of this provider be used now, and with which key? Gives the provider as the worker shall see it, the
    switch if the model is loaded on demand, the variables for the worker and the values to mask. There is no other server to turn to."""
    extra_env: dict[str, str] = {}
    secret_values: list[str] = []
    switch = local_models.selected(prov, model)
    worker_prov = prov
    if prov.get("model_switch_control"):
        worker_prov = {**prov, "models": [m for m in prov["models"] if m["id"] == model]}
    if switch:
        if not local_models.files_ready(switch):
            _refuse(paths, "provider_unavailable", "on-demand model runtime or weights unavailable", **ctx)
        worker_prov = {**worker_prov, "endpoint": switch["endpoint"]}
        if switch.get("auth_env"):
            key = secrets.token_urlsafe(32)
            switch["key"] = key
            secret_values.append(key)
            extra_env[harness.key_env] = key
        else:
            extra_env[harness.key_env] = "atlas-local"
    if harness.confined and (why := platforms.sandbox_refusal()):
        _refuse(paths, "isolation_unavailable", why, **ctx)
    if harness.local_only:
        if prov.get("endpoint") and not switch:
            # When the primary is intentionally unloaded, the existing slot/hold
            # reports busy instead of a misleading endpoint-down refusal.
            resource = coordination.local_resource(prov["endpoint"])
            hold = coordination.active_hold(resource) if resource else None
            if hold and not coordination.is_switch(hold):
                _refuse(paths, "resource_held", f"local model is reserved: {hold.get('reason') or 'held'}{_hold_note(paths, hold)}", **ctx)
            h = None if hold else resolver.probe_provider(prov)     # during a switch the slot below decides
            if h and not h["healthy"] and not coordination.active_hold(resource):
                _refuse(paths, "provider_unavailable", f"local endpoint {h['url']} is not healthy", **ctx)
        ref = prov.get("api_key_ref")
        if ref and not switch:
            key = _read_secret(paths, ref)
            extra_env[harness.key_env] = key
            secret_values.append(key)
    return worker_prov, switch, extra_env, secret_values


def _refuse_busy(paths: AtlasPaths, pid: str, prov: dict, cap: int, waited: float | None, ctx: dict) -> NoReturn:
    """No place was free: say who holds it and what to do. A busy server and one that is down need different answers."""
    res_name = coordination.local_resource(prov.get("endpoint")) if prov.get("locality") == "local" else None
    qdiag_raw = coordination.queue_status(res_name) if res_name else None
    qdiag = (
        {
            "resource": qdiag_raw["resource"],
            "state": qdiag_raw["state"],
            "active_holder_count": len(qdiag_raw["active_holders"]),
            "queue_depth": qdiag_raw["queue_depth"],
            "estimated_wait_s": qdiag_raw["estimated_wait_s"],
            "estimate_basis": qdiag_raw["estimate_basis"],
        }
        if qdiag_raw is not None
        else None
    )
    provider_healthy = (prov.get("locality") != "local") or (not prov.get("endpoint")) or bool(resolver.probe_provider(prov).get("healthy"))
    hint = (f"check `{paths.command('resources queue' + (' ' + res_name if res_name else ''))}` or wait with --queue SECONDS; "
            f"provider_healthy={provider_healthy}")
    _refuse(paths, "concurrency_limit", f"all {cap} slot(s) for provider '{pid}' are busy; " +
            (f"waited {waited:.0f} s; {hint}" if waited is not None else f"retry later, or {hint}"),
            queue_diagnostics={"provider_healthy": provider_healthy, "queue": qdiag}, **ctx)


def start(paths: AtlasPaths, agent: str | None = None, task: str = "", cwd: str | None = None,
          provider: str | None = None, model: str | None = None, caller: str | None = None,
          readonly: bool = True, wait: bool = True, timeout: int | None = None,
          worker_policy: dict | None = None, client_ref: str | None = None, contribution_parent: str | None = None, assignment: str | None = None, project_lock: list | None = None,
          worker_search_path: str | None = None, retain_raw_trace: bool = True,
          no_tools: bool = False, max_output_tokens: int | None = None,
          reasoning_effort_override: str | None = None, skills: list[str] | None = None,
          queue_seconds: float | None = None, priority: str | None = None, cancelled=lambda: False) -> dict:
    """Run one delegated worker. If its local model is in use, wait up to `queue_seconds` for a turn (default: the
    home's policy); `priority` orders those who wait and `cancelled` ends the waiting. `client_ref` lets a caller that crashed find out whether its job was started
    (`find_job`). `skills` chooses among the skills the agent declares (None: all; its required ones always come along).
    `project_lock` is a lock the caller already holds on this project (a verified loop)."""
    if project_lock is not None and not wait:
        _fail("a caller that holds the project lock must wait for the run", "invalid")
    if client_ref is not None and not CLIENT_REF_RE.match(client_ref):
        _fail("invalid client reference", "invalid")
    if max_output_tokens is not None and (isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int) or max_output_tokens <= 0):
        _fail("max_output_tokens must be a positive integer", "invalid")
    if reasoning_effort_override is not None and reasoning_effort_override not in _contract.EFFORTS:
        _fail("invalid reasoning_effort_override", "invalid")
    if skills is not None and (not agent or not isinstance(skills, list) or not all(isinstance(s, str) for s in skills)):
        _fail("skills must be a list of skill ids of an agent", "invalid")
    paths.ensure_private_dirs()
    inputs = [paths.config / name for name in ("policy.yaml", "projects.yaml", "providers.yaml")]
    inputs += [paths.sandbox / "local-worker.sb", paths.defaults / "policy.yaml", paths.defaults / "providers.yaml", config.policy_approval_file(paths)]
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
    if gate := coordination.maintenance_gate_active():
        _fail(f"Atlas runtime maintenance is in progress ({gate.get('reason') or 'upgrade'}); retry after it finishes", "upgrade_in_progress")
    # 1. resolve
    profile = ADHOC_PROFILE
    if agent:
        st = _agents.get_agent(paths, agent, with_instructions=True)
        profile = st.get("profile") or {}
        for path in (paths.config / "skills.yaml", *(paths.global_skills / s for s in profile.get("skills") or []),
                     *(paths.versions / "skills" / s for s in profile.get("skills") or [])):
            authorization[str(path)] = digest_path(path)      # their text goes to the worker, so it must not change before the launch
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
    attribution = {}
    if assignment is not None:
        attribution = contribution.registration(paths.state, proj.get("id"), assignment)
    # Refusals from here on can be bound to the registered task and recorded as blocked launches.
    ctx.update({"_contribution_project": proj.get("id"), "_contribution_assignment": assignment,
                "_contribution_attribution": attribution})
    # 4. provider delegation
    pid = res["provider"]
    prov = config.providers(paths)[pid]
    if not prov.get("delegation_authorized", False):
        _refuse(paths, "delegation_unauthorized",
                f"provider '{pid}' is not delegation_authorized (owner approval needed in config/providers.yaml)", **ctx)
    executor = prov.get("executor", "none")
    if executor not in workers.HARNESSES:
        _refuse(paths, "provider_unavailable", f"provider '{pid}' has no executor", **ctx)
    if reason := resolver.untested_here(executor):
        _refuse(paths, "isolation_unavailable", reason, **ctx)
    harness, worker = workers.facts(executor), workers.adapter(executor)
    if no_tools and not harness.without_tools:              # never drop a restriction silently
        able = ", ".join(name for name, h in workers.HARNESSES.items() if h.without_tools)
        _refuse(paths, "no_tools_unsupported", f"a run without tools needs one of these workers: {able}; provider '{pid}' uses {executor}", **ctx)
    # our own sandbox keeps a worker without file access out of the folder; every other worker gets all of it
    if (fs != "none" or not harness.confined) and (nested := _policy.nested_refusal(
            paths, cwdp, agent=agent, provider=pid, model=res.get("model"), need_write=need_write,
            sandboxed=harness.confined)):
        _refuse(paths, "workspace_unauthorized", nested, **ctx)
    # 5. the agent's parts: a required or chosen one that cannot be delivered stops the run here, before any worker or model
    delivered = None
    progressive_items: list[dict] = []
    demands = (profile.get("required") or {}).get("restrictions") or []
    prog_cap = workers.progressive_support(executor, demands)
    want_progressive = (not no_tools) and fs != "none" and prog_cap["supported"] and pol["delivery"].get("progressive", "auto") != "off"
    if agent:
        try:
            delivered = deliver(paths, agent, profile, instructions, prov, pid, pol["delivery"], skills,
                                 _capabilities(profile, prov, res.get("model"), fs=fs, write=need_write, no_tools=no_tools),
                                 progressive=want_progressive)
        except ValueError as e:
            _refuse(paths, "unknown_skill", str(e), **ctx)
        progressive_items = delivered.pop("progressive_items", None) or []
        delivered["progressive_support"] = prog_cap
        instructions += delivered.pop("text")
        if delivered["state"] == "blocked":
            _refuse(paths, "delivery_blocked", "not started: " + "; ".join(delivered["blocked"]), delivery=delivered, **ctx)
        notes += delivery.notes(delivered)
    limits_kept = restrictions.report(executor, demands)
    # 6. isolation: the system first, then the provider. No policy setting makes up for a system without a sandbox.
    if reason := platforms.sandbox_refusal():
        _refuse(paths, "isolation_unavailable", reason, **ctx)
    iso = prov.get("isolation", "none")
    if ex.get("sandbox_required", True) and iso not in workers.SANDBOXED \
            and not pol["allow_unsandboxed_cloud_runs"]:
        _refuse(paths, "isolation_unavailable",
                f"provider '{pid}' isolation is '{iso}' but the run requires a sandbox; use load mode, a sandboxed "
                f"provider (pi-local, codex), or owner policy allow_unsandboxed_cloud_runs", **ctx)
    # 7. delegation depth
    raw_depth = os.environ.get("ATLAS_DELEGATION_DEPTH", "0") or "0"
    try:
        cur = max(0, int(raw_depth))   # a negative value must not buy extra depth
    except ValueError:
        _refuse(paths, "depth_exceeded", "ATLAS_DELEGATION_DEPTH is not an integer", **ctx)
    depth = cur + 1
    max_depth = min(int(ex.get("max_delegation_depth", 1)), int(pol["max_delegation_depth"]))
    if depth > max_depth:
        _refuse(paths, "depth_exceeded", f"delegation depth {depth} exceeds limit {max_depth}", **ctx)
    # 8. timeout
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
        _refuse(paths, "provider_unavailable", f"'{harness.binary}' not found on PATH", **ctx)
    worker_prov, switch, extra_env, secret_values = _reach_model(paths, prov, res["model"], harness, ctx)
    ask_env = {**_child_env(executor, depth, ""), "PATH": child_path}
    try:
        prepared = worker.prepare(bin_, cwdp, ask_env)
    except AtlasError as e:
        _refuse(paths, e.code, str(e), **ctx)
    # 9. maintenance gate & concurrency slot
    if gate := coordination.maintenance_gate_active():
        _refuse(paths, "upgrade_in_progress",
                f"Atlas runtime maintenance is in progress ({gate.get('reason') or 'upgrade'}); retry after it finishes", **ctx)
    cap = min(int(ex.get("max_concurrency", 1)), int(pol["max_concurrency"]),
              prov.get("max_concurrent_runs") or (1 if prov.get("locality") == "local" else 10**6))   # a local server: one worker at a time unless configured
    rule = queue_rule(paths, res["caller"])
    queue_seconds = rule["wait_seconds"] if queue_seconds is None else queue_seconds
    if cur:                 # a run inside a run: the outer one may hold the very slot this one would wait for
        queue_seconds = 0
    priority = priority or rule["priority"]
    asked = time.monotonic()
    try:
        slot_fh, slot_n = _acquire_worker(paths, pid, prov, cap, seconds=queue_seconds, priority=priority,
                                          project=str(proj.get("id") or ""), cancelled=cancelled)
    except coordination.CoordinationError as e:
        secret_values.clear()
        _refuse(paths, "resource_held" if e.code == "held" else "coordination_unavailable",
                str(e) + _hold_note(paths, getattr(e, "hold", None)), **ctx)
    if slot_fh is None:
        secret_values.clear()
        _refuse_busy(paths, pid, prov, cap, time.monotonic() - asked if queue_seconds else None, ctx)
    queued = round(time.monotonic() - asked, 1)
    own_lock = None
    try:
        if gate := coordination.maintenance_gate_active():
            _refuse(paths, "upgrade_in_progress",
                    f"Atlas runtime maintenance is in progress ({gate.get('reason') or 'upgrade'}); retry after it finishes", **ctx)
        if harness.local_only and prov.get("endpoint") and not switch:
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
        context_dir: Path | None = None
        if progressive_items and delivered is not None:
            try:
                bundle = context_bundle.materialize(
                    job_dir,
                    {"progressive_items": progressive_items},
                    job_id=job_id,
                    agent=agent or "",
                    manifest_data=delivery.manifest(delivered),
                )
            except context_bundle.ContextBundleError as e:
                _refuse(paths, "context_invalid", f"could not materialize job context bundle: {e}", **ctx)
            context_dir = Path(bundle["context_dir"])
            delivered["context_bundle"] = {k: bundle[k] for k in ("file_count", "total_bytes", "files")}
            instructions += "\n\n" + context_bundle.format_pointer_block(bundle, progressive_items) + "\n"
        mark, inside = None, {}
        if harness.confined:
            mark = owned.new_mark("run")
            inside = _policy.worker_closed_inside(paths, cwdp, agent=agent, provider=pid, model=res.get("model"))
            try:
                owned.Marked(mark)
            except owned.SandboxUnavailable as e:
                _refuse(paths, "isolation_unavailable", str(e), **ctx)
        try:
            launch = worker.launch(_contract.Run(
                program=bin_, model=None if res["model"] in (None, "inherit") else res["model"],
                task=task if need_write else f"{READONLY_NOTE}\n\n{task}", instructions=instructions, write=need_write, filesystem=fs,
                cwd=cwdp, job_dir=job_dir, paths=paths, provider=worker_prov, env=ask_env, demands=frozenset(demands), prepared=prepared,
                context_dir=context_dir, mark=mark, closed_inside=inside, no_tools=no_tools, max_output_tokens=max_output_tokens,
                effort=reasoning_effort_override))
        except AtlasError as e:
            _refuse(paths, e.code, str(e), **ctx)
        prompt, use_stdin = launch.prompt, launch.stdin
        argv = launch.argv if use_stdin else [*launch.argv, prompt]
        if platforms.WINDOWS and harness.confined:
            tmp = str(job_dir / "tmp")                # a confined worker has no account of its own: it writes to the job
            extra_env.update({**launch.env, "USERPROFILE": tmp, "TEMP": tmp, "TMP": tmp, "HOME": tmp})
        else:
            extra_env.update(launch.env)
        env = _child_env(executor, depth, job_id, extra_env)
        if worker_search_path is not None:
            env["PATH"] = child_path
        shown = [f"<task: {len(prompt.encode())} bytes>" if (a == prompt and not use_stdin) else
                 f"<instructions: {len(a.encode())} bytes>" if (instructions and a == instructions) else a
                 for a in argv]
        rec = {"job_id": job_id, "status": "starting", "agent": agent, "provider": pid,
               "requested_model": res["requested_model"], "model_source": res["model_source"],
               "provider_source": res["provider_source"], "caller": res["caller"], "caller_source": res["caller_source"],
               "cwd": str(cwdp), "project": proj.get("id"), "contribution_parent": contribution_parent, "attribution": attribution, "local": {"local": True, "cloud": False}.get(prov.get("locality")), "write": need_write, "account_mode": resolver.auth_label(prov),
               "isolation": iso, "timeout_s": eff_timeout, "depth": depth, "slot": f"{pid}.{slot_n}",
               "argv": shown, "created_at": now_iso(), "notes": notes, "executor": executor, "delivery": delivered, "restrictions": limits_kept,
               "worker_policy": wp, "client_ref": client_ref, "launcher_pid": os.getpid(),
               "launcher_start_time": owned.process_started(os.getpid()), "queued_s": queued, "priority": priority, "mark": mark}
        write_json(_job_file(paths, job_id), rec, 0o600)
        worker_cwd = launch.cwd if launch.cwd is not None else (job_dir / "work" if harness.confined and fs == "none" else cwdp)
        spec = {"job_id": job_id, "argv": argv, "env": env, "cwd": str(worker_cwd), "timeout": eff_timeout,
                "authorization": authorization, "mark": mark, "harness": bin_,
                "stdin": prompt if use_stdin else None, "executor": executor, "provider": pid,
                "requested_model": res["requested_model"], "account_mode": resolver.auth_label(prov),
                "agent": agent, "caller": res["caller"], "depth": depth, "write": need_write,
                "secret_values": secret_values,
                "model_switch": {**switch, "resource": coordination.local_resource(prov["endpoint"]), "job": job_id} if switch else None,
                "compact_bytes": int(pol["results"].get("compact_bytes", 4000)),
                "retain_raw_trace": retain_raw_trace,
                "project_cwd": str(cwdp),
                "context_dir": str(context_dir) if context_dir is not None else None,
                "stage": str(launch.stage) if launch.stage else None,
                "continuity_auto": pol.get("continuity", {}).get("mode") == "auto"}
        log_event(paths, "run.start", job=job_id, agent=agent, provider=pid, requested_model=res["requested_model"],
                  account_mode=resolver.auth_label(prov), caller=res["caller"], depth=depth,
                  readonly=not need_write, status="starting", queued_s=queued)
        if wait:
            fh, slot_fh = slot_fh, None
            mine, own_lock = own_lock, None
            return _public(_supervise(paths, spec, fh, mine, [x.fileno() for x in project_lock or []]))
        _spawn_supervisor(paths, spec, slot_fh, project_lock or [])
        return {"job_id": job_id, "status": "running", "provider": pid, "requested_model": res["requested_model"],
                "timeout_s": eff_timeout, "notes": notes, "delivery": delivered,
                "next": f"poll with job('{job_id}'); fetch output with result(<handle>) when finished"}
    finally:
        if slot_fh is not None:
            slot_fh.close()          # supervisor (or nobody, on error) keeps/drops the lock
        for fh in own_lock or []:
            fh.close()
        secret_values.clear()


def _take_again(paths_: list[str]) -> list | None:
    """The locks of the run again, by name: a Windows lock belongs to the process that took it, so a child cannot
    inherit it. Each path is opened and its lock taken, again every 0.05 seconds for at most 10 seconds; None when
    one is still taken meanwhile."""
    end, out = time.monotonic() + 10, []
    for path in paths_:
        fh = os.fdopen(platforms.open_nofollow(path, os.O_RDWR), "a+", encoding="utf-8")
        while True:
            try:
                platforms.lock(fh, blocking=False)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    return None
                time.sleep(0.05)
        out.append(fh)
    return out


def _spawn_supervisor(paths: AtlasPaths, spec: dict, slot_fh, project_lock: list) -> None:
    job_id = spec["job_id"]
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update(ATLAS_HOME=str(paths.root), ATLAS_TARGET_HOME=str(paths.home),
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    if "ATLAS_COORDINATION_DIR" in os.environ:
        env["ATLAS_COORDINATION_DIR"] = os.environ["ATLAS_COORDINATION_DIR"]
    err = open(paths.jobs / job_id / "supervisor.err", "ab")
    os.chmod(err.name, 0o600)
    try:
        sup = subprocess.Popen([owned.python(), "-P", "-m", "atlas_core.runner", "--supervise", job_id],      # -P: nothing is imported from the working folder
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, env=env,
                               cwd=str(paths.root), close_fds=True,
                               **platforms.passed([slot_fh.fileno(), *(fh.fileno() for fh in project_lock)]),
                               **platforms.apart())
    finally:
        err.close()
    _update_job(paths, job_id, supervisor_pid=sup.pid, supervisor_start_time=owned.process_started(sup.pid))
    if platforms.WINDOWS:                     # a lock cannot be handed over: the child takes it again from the name
        handed = {"slot_path": platforms.path_of(slot_fh.fileno()), "lock_paths": [platforms.path_of(fh.fileno()) for fh in project_lock]}
        slot_fh.close()
        for fh in project_lock:
            fh.close()
    else:
        handed = {"slot_fd": slot_fh.fileno(), "lock_fds": [fh.fileno() for fh in project_lock]}
    payload = json.dumps({**spec, **handed}).encode()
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
    if platforms.WINDOWS:                     # a lock cannot be handed over: it is taken again from the name
        slot_path, lock_paths = spec.pop("slot_path", None), spec.pop("lock_paths", [])
        held = _take_again(([slot_path] if slot_path else []) + list(lock_paths))
        if held is None:
            _close_job(paths, job_id, "failed", "resource_held", "the reservation of this run was taken meanwhile")
            return 1
        slot_fh = held.pop(0) if slot_path else None
        _supervise(paths, spec, slot_fh, held)
        return 0
    fd = spec.pop("slot_fd", None)
    fh = os.fdopen(fd, "a+") if isinstance(fd, int) else None
    fds = spec.pop("lock_fds", [])
    _supervise(paths, spec, fh, [os.fdopen(n, "a+") for n in fds], fds)
    return 0


# ------------------------------------------------------------- job queries

def _supervised(rec: dict) -> bool:
    """Somebody is still there to enforce the timeout and record the result."""
    if rec.get("supervisor_pid"):
        return owned.same_process(rec["supervisor_pid"], rec.get("supervisor_start_time"))
    return owned.same_process(rec.get("launcher_pid"), rec.get("launcher_start_time"))


def liveness(paths: AtlasPaths, rec: dict) -> dict:
    """Mark a job 'lost' if it claims to be active but no owned process remains."""
    if rec.get("status") not in ACTIVE:
        return rec
    if _supervised(rec) or owned.same_process(rec.get("keeper_pid"), rec.get("keeper_start_time")):
        return rec                                # the keeper is about to end the run of a dead supervisor
    if rec.get("keeper_pid"):                     # both are gone: nobody enforces a limit or can collect a result
        if not _end_run(rec):
            return rec
    elif owned.same_process(rec.get("pgid"), rec.get("start_time")):         # written by an older Atlas
        return rec
    if "launcher_pid" not in rec and not rec.get("supervisor_pid"):      # written by an older Atlas: only age can tell
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(rec.get("created_at"))
        except (TypeError, ValueError):
            age = timedelta(days=1)
        if age < timedelta(seconds=int(rec.get("timeout_s") or 0) + 60):
            return rec
    return _close_job(paths, rec["job_id"], "lost", "lost", "no Atlas-owned process remains for this job")


def _end_run(rec: dict) -> bool:
    """End what still runs of a job that nobody watches: its recorded process group, and everything with its mark."""
    if owned.same_process(rec.get("pgid"), rec.get("start_time")):
        owned.kill_group(rec["pgid"])
    gone = owned.Marked(rec["mark"]).kill()[1] if rec.get("mark") else True
    return gone and not owned.same_process(rec.get("pgid"), rec.get("start_time"))


def job(paths: AtlasPaths, job_id: str) -> dict:
    rec = read_json(_job_file(paths, job_id))
    if not rec:
        _fail(f"no job '{job_id}'", "not_found")
    rec = liveness(paths, rec)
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
    return [{k: v for k, v in _public(liveness(paths, r)).items() if k not in ("argv", "result")} for r in recs[: max(int(limit), 1)]]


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
        cur = owned.process_started(pgid)
        if cur is None:
            killed.append({"target": name, "pgid": pgid, "result": "already_gone"})
        elif not st or cur != st:
            refused.append({"target": name, "pgid": pgid,
                            "reason": "process start time does not match the record (pid reused or not owned by "
                                      "Atlas); refusing to signal it"})
        else:
            killed.append({"target": name, **owned.kill_group(pgid, mark=rec.get("mark"))})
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
        if not _supervised(cur_rec) and (not cur_rec.get("pgid") or not owned.group_alive(cur_rec["pgid"])) and _end_run(cur_rec):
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
    rec = _agents.lifecycle(paths, slug)
    out_skills = []
    for sid in prof.get("skills") or []:
        s = dependencies.approved(paths, rec, _skills.get_skill(paths, sid))
        if s and s["valid"] and s["enabled"] and (s.get("refused") or ("",))[0] != "invalid":       # your own session may read an installed skill that no approval covers
            out_skills.append({"id": sid, "scope": "shared", "name": s["name"], "description": s["description"],
                               "path": str(Path(s["path"]) / "SKILL.md"), "approved": "fingerprint" in s, "newer_installed": bool(s.get("newer"))})
        else:
            out_skills.append({"id": sid, "scope": "shared", "error": (s or {}).get("refused", ("", "missing, invalid or disabled"))[1]})
    adir = _agents.agent_dir(paths, slug)
    for sid in prof.get("private_skills") or []:
        info = _skills.check_skill_dir(adir / "skills" / sid)
        out_skills.append({"id": sid, "scope": "private", "name": info["name"], "description": info["description"],
                           "path": str(adir / "skills" / sid / "SKILL.md"),
                           **({"error": "; ".join(info["errors"])} if not info["valid"] else {})})
    refs = adir / "references"
    out_refs = [{"id": f.relative_to(refs).as_posix(), "path": str(f)} for f in sorted(refs.rglob("*")) if f.is_file() and not is_link(f)]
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
        "references": out_refs,
        "required": prof.get("required") or {},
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
