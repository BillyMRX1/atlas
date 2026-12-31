"""Exclusive on-demand model lifecycle, using Atlas's existing cross-home slot."""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable

from . import config, coordination, owned, resolver


# File names of common model servers. A provider's `model_processes` adds others.
MODEL_PROCESSES = ("llama-server", "llama-cli", "llama-bench", "ollama", "mlx_lm.server", "vllm")


class SwitchError(RuntimeError):
    pass


def selected(prov: dict, model: str | None) -> dict | None:
    for entry in prov.get("models") or []:
        if entry["id"] == model and entry.get("on_demand"):
            return {"model": model, "primary_endpoint": prov["endpoint"],
                    "primary_health_path": prov.get("health_path"), "control": prov["model_switch_control"],
                    "processes": server_names(prov), **entry["on_demand"]}
    return None


def server_names(prov: dict) -> list[str]:
    """Programs that count as model servers of this provider: the configured ones and those that run its on-demand models."""
    own = [Path(m["on_demand"]["argv"][0]).name for m in prov.get("models") or [] if m.get("on_demand") and m["on_demand"].get("argv")]
    return [*(prov.get("model_processes") or []), *(n for n in own if not n.lower().startswith(("python", "node", "env", "bash", "sh", "zsh", "ruby", "perl")))]


def files_ready(spec: dict) -> bool:
    return (os.access(spec["control"], os.X_OK)
            and os.access(spec["argv"][0], os.X_OK)
            and all(Path(p).is_file() for p in spec.get("files", [])))


def _http(endpoint: str, path: str, key: str | None = None) -> dict | None:
    url = endpoint.rstrip("/")[:-3] if endpoint.rstrip("/").endswith("/v1") else endpoint.rstrip("/")
    try:
        req = urllib.request.Request(url + path, headers={"Authorization": f"Bearer {key}"} if key else {})
        with resolver.LOCAL_OPENER.open(req, timeout=2) as response:
            if response.status == 200:
                return json.load(response)
    except (OSError, ValueError):
        return None
    return None


def _ready(spec: dict) -> bool:
    data = _http(spec["endpoint"], "/v1/models", spec.get("key")) or {}
    return any(m.get("id") == spec["model"] for m in data.get("data", []))


def _primary_ready(spec: dict) -> bool:
    return resolver.probe_provider({"endpoint": spec["primary_endpoint"], "health_path": spec.get("primary_health_path")})["healthy"]


def _processes(extra=()) -> list[str]:
    return [line.split()[0] for line in _command_lines(extra)]


def _command_lines(extra=()) -> list[str]:
    """Running model servers, so that two large models are never loaded at once. Only looks; never signals a process.
    An entry matches a program's file name, a `python -m <entry>` module, or, if it contains a space or a slash, any part of the command line."""
    result = subprocess.run(["/bin/ps", "-axo", "args="], capture_output=True, text=True, check=True, encoding="utf-8")
    names = {*MODEL_PROCESSES, *extra}
    parts = [n for n in names if " " in n or "/" in n]
    found = []
    for line in result.stdout.splitlines():
        argv = line.split()
        if not argv:
            continue
        module = argv[argv.index("-m") + 1] if "-m" in argv[:-1] and "python" in Path(argv[0]).name.lower() else None
        script = Path(argv[1]).name if len(argv) > 1 and "python" in Path(argv[0]).name.lower() else None
        if Path(argv[0]).name in names or module in names or script in names or any(p in line for p in parts):
            found.append(line)
    return found


def _empty_models(extra=(), timeout: float = 30) -> None:
    end = time.monotonic() + timeout
    while _processes(extra):
        if time.monotonic() >= end:
            raise SwitchError("another model server is still running; refusing to load a second model")
        time.sleep(0.5)


def _memory_ready(minimum: int) -> None:
    import re
    result = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, check=True, encoding="utf-8")
    match = re.search(r"free percentage: (\d+)%", result.stdout)
    if not match or int(match[1]) < minimum:
        raise SwitchError("insufficient recovered memory for the requested model")


def _clients(endpoint: str) -> list[str]:
    """Processes that are connected to the server right now. Unknown counts as none."""
    at = config.local_endpoint(endpoint)
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-nP", f"-iTCP:{at[1]}", "-sTCP:ESTABLISHED", "-Fpn"], capture_output=True, text=True, timeout=10, encoding="utf-8")
    except (OSError, TypeError, subprocess.SubprocessError):
        return []
    pid, found = "", []
    for line in r.stdout.splitlines():
        if line[:1] == "p":
            pid = line[1:]
        elif line[:1] == "n" and line.endswith(f":{at[1]}") and pid not in found:
            found.append(pid)
    return found


def _drain(spec: dict, parent) -> None:
    """Programs outside Atlas talk to the main server directly. Their running requests are finished, not cut off."""
    end = time.monotonic() + spec.get("drain_seconds", 60)
    while _clients(spec["primary_endpoint"]):
        if _closed(parent, 0.5):
            raise SwitchError("job stopped before the switch")
        if time.monotonic() >= end:
            raise SwitchError("another program is using the primary model server; it was not stopped. Try again later")


def _control(spec: dict, action: str, log, timeout: float) -> None:
    result = subprocess.run([spec["control"], action], stdout=log, stderr=log, timeout=timeout)
    if result.returncode:
        raise SwitchError(f"primary service {action} failed")


def _stop(proc: subprocess.Popen | None) -> None:
    if proc is not None:
        owned.stop_child(proc, ((signal.SIGINT, 45), (signal.SIGTERM, 10), (signal.SIGKILL, None)))


def _closed(stream, timeout: float = 0) -> bool:
    return bool(select.select([stream], [], [], timeout)[0])


def _guard(spec: dict, parent, log, report: Callable[[dict], None],
           cleaning: Callable[[], None] = lambda: None) -> bool:
    """Own server and hold until restoration. Parent pipe EOF means normal or
    abrupt supervisor termination; inherited slot remains held during cleanup."""
    resource = spec["resource"]
    job = spec["job"]
    proc = None
    held = switched = ready = False
    restored = True
    try:
        if not files_ready(spec):
            raise SwitchError("the on-demand model's program or files are unavailable")
        if not _primary_ready(spec):
            raise SwitchError("the primary model server is not healthy, so its model cannot be switched")
        if _http(spec["endpoint"], "/v1/models") is not None:
            raise SwitchError("the on-demand model's endpoint is already in use")
        coordination.hold(resource, reason=f"Atlas on-demand model {spec['model']} ({job})", by=job,
                          kind=coordination.SWITCH, phase="waiting for running requests")
        held = True
        _drain(spec, parent)
        coordination.note(resource, job, phase="switching")
        switched = True
        _control(spec, "stop", log, 90)
        if _primary_ready(spec):
            raise SwitchError("the primary model server is still answering after it was stopped")
        _empty_models(spec.get("processes") or ())
        _memory_ready(spec.get("minimum_free_percent", 80))
        if _closed(parent):
            raise SwitchError("job stopped before model startup")
        coordination.note(resource, job, phase="loading")
        env = dict(os.environ)
        if spec.get("auth_env"):
            env[spec["auth_env"]] = spec["key"]
        proc = subprocess.Popen(spec["argv"], stdout=log, stderr=log, start_new_session=True,
                                stdin=subprocess.DEVNULL, close_fds=True, env=env)
        coordination.note(resource, job, server_pid=proc.pid, server_started=_started(proc.pid))
        end = time.monotonic() + spec.get("startup_seconds", 180)
        while not _ready(spec):
            if proc.poll() is not None:
                raise SwitchError(f"the on-demand model exited during startup ({proc.returncode})")
            if _closed(parent, 0.5):
                raise SwitchError("job stopped during model startup")
            if time.monotonic() >= end:
                raise SwitchError("the on-demand model did not start in time")
        ready = True
        coordination.note(resource, job, phase="on-demand model in use")
        report({"ready": True, "pid": proc.pid, "model": spec["model"]})
        while not _closed(parent, 1):
            if proc.poll() is not None or _primary_ready(spec):
                raise SwitchError("the on-demand model exited, or the primary model server came back early")
    except (OSError, ValueError, subprocess.SubprocessError, coordination.CoordinationError, SwitchError) as exc:
        report({"ready": False, "error": str(exc)[:300]})
    finally:
        cleaning()              # from here on, a signal must not interrupt the restoration
        try:
            if switched:
                coordination.note(resource, job, phase="restoring")
            _stop(proc)
            if switched:
                if not _primary_ready(spec):
                    _empty_models(spec.get("processes") or ())
                    _control(spec, "start", log, 650)
                if not _primary_ready(spec):
                    raise SwitchError("the primary model server did not come back")
            if held and (coordination.active_hold(resource) or {}).get("by") == job:
                coordination.unhold(resource)
            report({"restored": True})
        except (OSError, ValueError, subprocess.SubprocessError, coordination.CoordinationError, SwitchError) as exc:
            # Leave the hold in place on restoration failure. No automatic
            # competing load can be allowed until the owner resolves it.
            report({"restored": False, "error": str(exc)[:300]})
            restored = False
            try:
                coordination.note(resource, job, phase="failed")
            except (OSError, coordination.CoordinationError):
                pass
    return ready and restored


def _started(pid: int) -> str | None:
    """A single failed look must not cost the later recovery its proof."""
    for _ in range(5):
        if at := owned.process_started(pid):
            return at
        time.sleep(0.2)
    return None


def _stop_orphan(hold: dict) -> None:
    """End the on-demand server that this switch started, if it outlived its guardian. The start time proves that it is
    that process and not a later one with the same number. No other process is ever touched."""
    pid, started = hold.get("server_pid"), hold.get("server_started")
    if not isinstance(pid, int) or pid <= 1 or not started:
        return
    for number, seconds in ((signal.SIGINT, 45), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        if owned.process_started(pid) != started:
            return
        owned.signal_group(pid, number)         # the server leads its own group
        end = time.monotonic() + seconds
        while time.monotonic() < end and owned.process_started(pid) == started:
            time.sleep(0.2)


def recover(prov: dict, resource: str, *, start: bool = True) -> bool:
    """Finish a switch whose process died (killed, power cut) and lift its hold. False if a switch is still going on.

    Age never matters. What counts: the hold is one that Atlas placed, no process owns the switch any more
    (its lock is free), and the main server answers or, with `start`, comes back. Otherwise the hold stays."""
    if not coordination.is_switch(coordination.active_hold(resource)):
        raise SwitchError("this is no leftover of a model switch; a reservation is lifted only by whoever made it")
    slots = coordination.claim(resource)
    if slots is None:
        return False
    try:
        hold = coordination.active_hold(resource)
        if not coordination.is_switch(hold):
            return hold is None
        extra, control = server_names(prov), prov.get("model_switch_control")
        for m in prov.get("models") or []:
            if (d := m.get("on_demand")) and _clients(d["endpoint"]):
                raise SwitchError(f"a program still uses the on-demand model '{m['id']}'; try again when it has ended")
        if start:
            _stop_orphan(hold)
        for m in prov.get("models") or []:
            if (d := m.get("on_demand")) and _http(d["endpoint"], "/v1/models") is not None:
                raise SwitchError(f"the on-demand model '{m['id']}' still runs without its job; stop it first")
        spec = {"primary_endpoint": prov["endpoint"], "primary_health_path": prov.get("health_path"), "control": control}
        if not _primary_ready(spec):
            if not start or not control:
                raise SwitchError("the primary model server does not answer")
            _empty_models(extra, 5)
            coordination.note(resource, str(hold.get("by")), phase="restoring")
            try:
                _control(spec, "start", subprocess.DEVNULL, 650)
            finally:
                coordination.note(resource, str(hold.get("by")), phase="failed")
            if not _primary_ready(spec):
                raise SwitchError("the primary model server did not come back")
        coordination.unhold(resource)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        raise SwitchError(str(e)[:300]) from e
    finally:
        for fh in slots:
            coordination.release(fh)


def state(prov: dict, row: dict) -> tuple[str, str]:
    """(state, explanation) of a local model server, for people and programs. `row` is its entry in `coordination.status`."""
    hold, used = row.get("hold"), row.get("in_use") or []
    if hold and not coordination.is_switch(hold):
        return "reserved", f"{hold.get('reason') or 'reserved'}, until {hold.get('until') or 'somebody releases it'}"
    if hold:
        phase = hold.get("phase")
        if used:
            return {"loading": "loading", "on-demand model in use": "on_demand", None: "on_demand"}.get(phase, "switching"), f"{hold.get('reason')}: {phase or 'going on'}"
        if phase == "failed":
            return "failed", "the primary model server was not restored after a switch; `resources recover` tries again"
        return "stale", "a switch was interrupted; the next run or `resources recover` finishes it"
    if not resolver.probe_provider(prov)["healthy"]:
        at = config.local_endpoint(prov.get("endpoint"))
        try:
            lines = _command_lines(server_names(prov))
        except (OSError, subprocess.SubprocessError):          # not allowed to list programs, for example inside a sandbox
            return "offline", "the server does not answer from here"
        starting = at and any(str(at[1]) in line.split() or f":{at[1]}" in line or f"={at[1]}" in line for line in lines)
        return ("loading", "the server's process runs but does not answer yet") if starting else ("offline", "the server does not answer")
    if used:
        return "busy", f"used by {used[0].get('label') or 'a run'} since {used[0].get('since')}"
    return "ready", ""


class Lease:
    def __init__(self, spec: dict, slot_fd: int, log: Path):
        self.ready = False
        self.proc = subprocess.Popen([sys.executable, "-P", "-m", "atlas_core.local_models", str(slot_fd), str(log)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     start_new_session=True, close_fds=True, pass_fds=(slot_fd,),
                                     env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        try:
            self.proc.stdin.write((json.dumps(spec) + "\n").encode())
            self.proc.stdin.flush()
        except BaseException:
            self.proc.stdin.close()
            self.proc.wait()
            self.proc.stdout.close()
            raise

    def wait_ready(self, cancelled: Callable[[], bool], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not cancelled():
            if _closed(self.proc.stdout, 0.25):
                line = self.proc.stdout.readline()
                data = json.loads(line) if line else {}
                if data.get("ready"):
                    self.ready = True
                    return
                raise SwitchError(data.get("error", "model switch supervisor exited"))
        raise SwitchError("job cancelled or timed out during model switch")

    def close(self) -> None:
        self.proc.stdin.close()
        # The guardian retains the slot independently until restoration ends.
        self.proc.wait()
        records = [json.loads(line) for line in self.proc.stdout if line.strip()]
        self.proc.stdout.close()
        restored = next((r for r in reversed(records) if "restored" in r), {})
        if not restored.get("restored"):
            raise SwitchError(restored.get("error", "model switch supervisor did not confirm restoration"))
        if self.ready and any(r.get("ready") is False for r in records):
            raise SwitchError(next(r["error"] for r in records if r.get("ready") is False))


def _detach(slot_fd: int) -> int:
    """Go on in a process that is no descendant of the caller. Tools that stop a command often end its whole
    process tree, sessions included, and a guardian killed while it restores the primary model leaves its hold
    behind. The first process stays as a stand-in, so the caller can still wait for the guardian: it ends with
    the code that the guardian writes to the returned descriptor, or with 1 if the guardian dies."""
    done, result = os.pipe()
    middle = os.fork()
    if middle:
        os.close(result)
        os.close(slot_fd)
        os.waitpid(middle, 0)
        code = os.read(done, 1)
        os._exit(code[0] if code else 1)
    os.close(done)
    os.setsid()
    if os.fork():
        os._exit(0)
    return result


def main() -> int:
    # The inherited descriptor ensures the same machine-wide slot stays locked
    # if the Atlas worker supervisor is killed before the primary model is restored.
    fd, log_path = int(sys.argv[1]), Path(sys.argv[2])
    os.fstat(fd)
    os.environ.pop("PYTHONPATH", None)       # Atlas's own packages; a model server written in Python must not load them
    result = _detach(fd)
    spec = json.loads(sys.stdin.buffer.readline())
    stopping = False

    def cleaning():
        nonlocal stopping
        stopping = True

    # Terminations of the child itself should clean up too, once: a repeated signal must not stop the cleanup.
    def stop(*_):
        if not stopping:
            cleaning()
            raise SwitchError("model switch guardian stopped")
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, stop)
    with log_path.open("ab", buffering=0) as log:
        def report(data):
            # The caller may be gone, so the outcome also goes to the job's log.
            line = json.dumps(data)
            try:
                log.write(f"atlas: {line}\n".encode())
            except OSError:
                pass
            try:
                print(line, flush=True)
            except OSError:
                pass
        code = 0 if _guard(spec, sys.stdin.buffer, log, report, cleaning) else 1
    os.write(result, bytes([code]))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
