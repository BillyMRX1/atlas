"""Runs one execution, step by step, in its own process. A host may die at any moment; another one then continues.

Order that makes this safe: an attempt is saved before its work is launched, the launched work carries the attempt's
id (runner reference, or a child process that waits for "go"), and work outlives the host. So a new host can always
tell "never started" from "still running", "finished" and "unknown". Unknown work is repeated only if repeating it is
harmless. Every write needs the current fence, so a host that was replaced can no longer change anything.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import jsonschema

from .. import config, coordination, job_states, owned, platforms, runner
from ..errors import AtlasError
from ..events import log_event
from ..fsutil import read_json, sha256_file, write_json
from ..paths import AtlasPaths
from ..redact import redact
from . import admission, context, planning, records, resources
from .store import TERMINAL, Store
from ..platforms import is_link

LEASE, BEAT, POLL = 60, 10.0, 0.3
STOP_GRACE = 25.0               # a step child first stops its sandbox, which may take 10 s
MAX_WAIT, MAX_RUNTIME = 21600, 3600
MAX_FILES = 50
QUEUE = 600                     # an agent step waits this long in the local model's queue; then its run waits as before
INPUT_REFUSED = 65              # work on request: a command's exit code for "these inputs cannot be used"


class Stopped(Exception):
    """The work must end now. `outcome`: cancelled or timed_out."""

    def __init__(self, outcome: str, error: str):
        super().__init__(error)
        self.outcome = outcome


class LeaseLost(Exception):
    """Another host owns this execution. Leave everything as it is."""


def open_store(paths: AtlasPaths) -> Store:
    return Store(paths.scheduler / "scheduler.db", paths.schemas / "scheduler-store.sql")


def run_dir(paths: AtlasPaths, xid: str, aid: str) -> Path:
    return paths.scheduler / "runs" / xid / aid


def child_env(paths: AtlasPaths) -> dict[str, str]:
    """What scheduler processes inherit: the runner's short list plus the folders Atlas uses. No secrets."""
    keep = (*runner.ENV_KEEP, "CLAUDE_CONFIG_DIR", "CODEX_HOME", "ATLAS_COORDINATION_DIR", "ATLAS_RUNTIME_DIR")
    return {k: os.environ[k] for k in keep if k in os.environ} | {
        "ATLAS_HOME": str(paths.root), "ATLAS_TARGET_HOME": str(paths.home), "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "PYTHONDONTWRITEBYTECODE": "1"}


class Host:
    def __init__(self, paths: AtlasPaths, xid: str, fence: int | None = None):
        self.paths, self.xid = paths, xid
        self.store = open_store(paths)
        self.name = f"host-{os.getpid()}-{secrets.token_hex(3)}"
        self.state = "running"
        self._gone, self._cancel = threading.Event(), threading.Event()
        me = (self.name, LEASE, os.getpid(), owned.process_started(os.getpid()) or "unknown")
        row = self.store.execution(xid)
        self.fence = None
        if row and fence is None:
            self.fence = self.store.claim(xid, *me, alone=row["definition"].get("overlap", "skip") != "allow")
        elif row:
            self.fence = self.store.take_over(xid, fence, *me)
        if self.fence is not None:
            self.row = self.store.execution(xid)
            self.state = self.row["state"]
            self.definition = self.row["definition"]
            used = sum((a["ended_at"] or self.store._now()) - a["started_at"] for a in self.store.attempts(xid))
            self.deadline = time.monotonic() + self.definition.get("max_runtime_seconds", MAX_RUNTIME) - used
            threading.Thread(target=self._beat, daemon=True).start()

    # ---- lease

    def _beat(self) -> None:
        """Renew the lease and watch for a cancel request, on a separate connection."""
        with open_store(self.paths) as s:
            due = 0.0
            while not self._gone.is_set():
                try:
                    if time.monotonic() >= due:
                        flag = s.renew(self.xid, self.fence, LEASE)
                        due = time.monotonic() + BEAT
                        if flag is None:
                            self._gone.set()
                    if (s.execution(self.xid) or {}).get("cancel_requested"):
                        self._cancel.set()
                except Exception:              # a busy database: the next round tries again, the lease is longer than that
                    pass
                self._gone.wait(1.0)

    def check(self) -> None:
        if self._gone.is_set():
            raise LeaseLost
        if self._cancel.is_set():
            raise Stopped("cancelled", "cancelled on request")
        if time.monotonic() > self.deadline:
            raise Stopped("timed_out", "the run reached its max_runtime_seconds")

    def move(self, to: str, reason: str | None = None, **kw) -> None:
        if to != self.state:
            if not self.store.transition(self.xid, to, expect=self.state, actor=self.name, fence=self.fence, reason=reason, **kw):
                raise LeaseLost
            self.state = to

    # ---- the run

    def run(self) -> str | None:
        """Returns the state this execution was left in, or None if it belongs to another host."""
        if self.fence is None:
            return None
        try:
            self._steps()
        except LeaseLost:
            return None
        except Exception as e:                 # a defect in the scheduler: say so, never pretend
            log_event(self.paths, "schedule.error", execution=self.xid, error=f"{e.__class__.__name__}: {e}"[:300])
            try:
                self.move("interrupted", f"scheduler error: {e.__class__.__name__}")
            except LeaseLost:
                return None
        finally:
            self._gone.set()
        return self.state

    def _steps(self) -> None:
        gate = admission.Admission(self.paths, self.store)
        while True:
            attempts = self.store.attempts(self.xid)
            open_ = next((a for a in attempts if a["phase"] != "done"), None)
            if open_:
                step = next(s for s in self.definition["work"] if s["id"] == open_["step_id"])
                if not self._finish_step(open_, step, self._guard(lambda a=open_, s=step: self._resume(a, s), step)):
                    return
                continue
            done = admission.outcomes(attempts)
            step, skip = planning.step_order(self.definition["work"], done)
            for sid in skip:
                a = self.store.begin_attempt(self.xid, self.fence, sid)
                self.store.update_attempt(a["id"], self.fence, phase="done", outcome="skipped", error="a step it needs did not succeed")
            if skip:
                continue
            if step is None:
                final = planning.final_state([done.get(s["id"], "skipped") for s in self.definition["work"]])
                last = next((a for a in reversed(attempts) if a["outcome"] == final and a["error"]), None)
                asked = {a["error_category"] for a in attempts if a["outcome"] == "failed"} == {"input_refused"}
                return self.move(final, last["error"] if last else None, counts=not (final == "failed" and asked))
            try:
                self.check()
            except Stopped as e:
                return self.move(e.outcome, str(e))
            d = gate.decide(self.row, steady=False)
            if d.action == "wait":
                return self._wait(d.state, d.reason, d.retry_at)
            if not self._start_step(step, d):
                return

    def _wait(self, state: str, reason: str, not_before: int | None) -> None:
        limit = None if self.row["wait_deadline"] else self.store._now() + self.definition.get("max_wait_seconds", MAX_WAIT)
        self.move(state, reason, not_before=not_before, wait_deadline=limit)

    def _start_step(self, step: dict, d: admission.Decision) -> bool:
        root = cwd = None
        problem = {"outcome": "failed", "category": d.category, "error": d.reason} if d.action == "fail" else None
        try:
            root, cwd = admission.project_root(self.paths, self.definition)
        except ValueError as e:
            problem = {"outcome": "failed", "category": "workspace_unauthorized", "error": str(e)}
        rights = {"project": self.definition["project"], "root": str(root), "write": bool(step.get("write") or step["kind"] == "agent_verified"), "agent": step.get("agent"),
                  "config": {n: sha256_file(self.paths.config / n) for n in ("policy.yaml", "projects.yaml", "providers.yaml", "commands.yaml")}}
        a = self.store.begin_attempt(self.xid, self.fence, step["id"], route=d.route, reasons=d.considered, authorization=rights)
        a = next(x for x in self.store.attempts(self.xid) if x["id"] == a["id"])
        if problem is None and step["kind"] == "approval":
            problem = {"outcome": "succeeded", "verification": {"check": "approved by the owner"}}
        if problem:
            return self._finish_step(a, step, problem)
        (run_dir(self.paths, self.xid, a["id"]) / "out").mkdir(parents=True, mode=0o700)
        return self._finish_step(a, step, self._guard(lambda: self._launch(a, step, d, root, cwd), step))

    def _guard(self, work, step: dict) -> dict:
        """Shared resources of the step's class are held while it runs."""
        cls, _ = admission.step_class(self.definition, step, None, {})
        self.locks = []
        try:
            for name in resources.HOLDS[cls]:
                fh = coordination.acquire(name, label=f"schedule {self.row['schedule_id']}", owner=str(self.paths.root))
                if fh is None:
                    return {"outcome": "failed", "category": "resource_busy", "error": f"'{name}' is in use"}
                self.locks.append(fh)
            return work()
        except coordination.CoordinationError as e:
            return {"outcome": "failed", "category": "resource_held" if e.code == "held" else "coordination_unavailable", "error": str(e)}
        except Stopped as e:
            return {"outcome": e.outcome, "category": "timeout" if e.outcome == "timed_out" else "cancelled", "error": str(e), "final": True}
        finally:
            for fh in self.locks:
                coordination.release(fh)

    def _finish_step(self, a: dict, step: dict, res: dict) -> bool:
        """Record what happened and decide what follows. False when this host has nothing more to do."""
        self._artifacts(a, step)
        if res["outcome"] == "succeeded" and (missing := self._missing_outputs(a, step)):
            res = {**res, "outcome": "failed", "category": "check_failed", "error": f"the step did not write '{missing[0]}'"}
        if res.get("category") == "nonzero_exit" and res.get("exit_code") == INPUT_REFUSED and self.definition["trigger"]["type"] == "manual":
            res = {**res, "category": "input_refused"}
        outcome, category = res["outcome"], res.get("category")
        done = {"phase": "done", "error_category": category, "error": redact(res.get("error") or "")[:500] or None, "exit_code": res.get("exit_code"),
                "observed_model": res.get("observed_model"), "verification": res.get("verification"), "usage": res.get("usage")}
        # A verified writer owns its entire retry budget. Only a refusal before
        # starting any job is eligible for scheduler deferral.
        verified = step["kind"] == "agent_verified"
        began = verified and runner.find_job(self.paths, f"{a['id']}.0") is not None
        may_retry = not verified or (category in planning.NOT_STARTED and not began)
        if may_retry and outcome in ("failed", "timed_out", "interrupted") and not res.get("final"):
            worked = sum(x["step_id"] == step["id"] and x["outcome"] != "not_started" for x in self.store.attempts(self.xid))
            local = step["kind"] == "agent" and not step.get("write") and (config.providers(self.paths).get((a["route"] or {}).get("provider")) or {}).get("locality") == "local"
            nxt = planning.after_failure(category or outcome, attempt=worked, retry=planning.merged_retry(self.definition, step), now=self.store._now(), read_only_local=local)
            if nxt.action != "stop":
                self.store.update_attempt(a["id"], self.fence, outcome="not_started" if nxt.action == "wait" else "retry", **done)
                if nxt.action == "wait":
                    self._wait(nxt.state, done["error"] or nxt.reason, nxt.not_before)
                else:
                    self.move("queued", nxt.reason, not_before=nxt.not_before)
                return False
        self.store.update_attempt(a["id"], self.fence, outcome=outcome, **done)
        if outcome in ("cancelled", "timed_out") and res.get("final"):
            self.move(outcome, done["error"])
            return False
        self.move("running")
        return True

    def _promised(self, step: dict) -> list[str]:
        return [o["file"] for o in self.definition.get("outputs") or [] if o["step"] == step["id"]]

    def _missing_outputs(self, a: dict, step: dict) -> list[str]:
        kept = {x["name"] for x in records.artifacts(self.store._db, a["id"])}
        return [f for f in self._promised(step) if f not in kept]

    def _artifacts(self, a: dict, step: dict) -> None:
        out = run_dir(self.paths, self.xid, a["id"]) / "out"
        first = {out / f for f in self._promised(step)}
        files = sorted((f for f in out.rglob("*") if f.is_file() and not is_link(f)), key=lambda f: (f not in first, f))[:MAX_FILES] if out.is_dir() else []
        for f in files:
            name = redact(str(f.relative_to(out)).replace("/", " "))
            try:
                records.add_artifact(self.store._db, a["id"], name, f, out)
            except records.RecordError:
                continue                       # an odd file name is not worth failing a finished step

    # ---- agent steps: a detached runner job

    def _stopped(self) -> bool:
        self.check()                # raises Stopped, which leaves the queue
        return False

    def _remaining(self, step: dict) -> int:
        self.check()
        return max(1, int(min(step.get("timeout_seconds") or 1800, self.deadline - time.monotonic())))

    def _launch(self, a: dict, step: dict, d: admission.Decision, root: Path, cwd: Path) -> dict:
        folder = run_dir(self.paths, self.xid, a["id"])
        self.check()
        if step["kind"] != "agent":
            return self._child(a, step, {"route": d.route, "cwd": str(cwd), "root": str(root)})
        wanted = (step.get("success") or {}).get("artifact")
        write_json(folder / "before.json", {"root": str(root), "artifact": sha256_file(root / wanted) if wanted else None})
        session = self.definition.get("session") or {}
        policy = session.get("policy", "fresh")
        task = context.build(step["task"], policy, root=root, summaries=self._history(session.get("history_runs", 1)) if policy == "fresh_with_task_history" else [])
        task += self._inputs(step)
        try:
            j = runner.start(self.paths, agent=step["agent"], task=task, cwd=str(cwd), provider=d.route["provider"], model=d.route["model"],
                             caller="scheduler", readonly=not step.get("write"), wait=False, timeout=self._remaining(step), client_ref=a["id"],
                             queue_seconds=min(QUEUE, self._remaining(step)), priority="scheduled", cancelled=self._stopped)
        except (AtlasError, ValueError) as e:
            return {"outcome": "failed", "category": getattr(e, "code", "invalid"), "error": str(e)}
        self.store.update_attempt(a["id"], self.fence, phase="running", job_id=j["job_id"])
        return self._follow_job(a, step, j["job_id"])

    def _inputs(self, step: dict) -> str:
        """What the steps named in `needs` produced, as quoted data: the worker cannot read Atlas's own folders."""
        blocks, room = [], context.MAX_TOTAL
        for need in step.get("needs") or []:
            a = next((x for x in reversed(self.store.attempts(self.xid)) if x["step_id"] == need and x["outcome"] in job_states.STEP_DONE), None)
            out = run_dir(self.paths, self.xid, a["id"]) / "out" if a else None
            files = sorted((f for f in out.rglob("*") if f.is_file() and not is_link(f) and f.suffix in (".txt", ".md", ".json", ".csv")), key=lambda f: (f.name == "stderr.txt", str(f))) if out and out.is_dir() else []
            for f in files:
                with open(f, errors="replace", encoding="utf-8") as fh:
                    block = context.quote(f"output of step {need}: {f.relative_to(out)}", fh.read(context.MAX_BLOCK + 1))
                if len(block) <= room:
                    blocks.append(block)
                    room -= len(block)
        return "".join("\n\n" + b for b in blocks)

    def _history(self, n: int) -> list[dict]:
        out = []
        for e in self.store.executions(self.row["schedule_id"], states=TERMINAL, limit=n):
            last = next((x for x in reversed(self.store.attempts(e["id"])) if x["outcome"]), None)
            f = run_dir(self.paths, e["id"], last["id"]) / "out" / "result.txt" if last else None
            text = f.read_text(errors="replace", encoding="utf-8")[:6000] if f and f.is_file() and not is_link(f) else (e["reason"] or "no output was kept")
            out.append({"when": time.strftime("%Y-%m-%d %H:%M", time.localtime(e["scheduled_for"])), "state": e["state"], "summary": text})
        return out

    def _follow_job(self, a: dict, step: dict, job_id: str) -> dict:
        try:
            while True:
                j = runner.job(self.paths, job_id)
                if j["status"] not in runner.ACTIVE:
                    break
                if not j["supervised"]:          # nobody enforces its time limit or can collect its result
                    runner.cancel(self.paths, job_id)
                    return {"outcome": "interrupted", "category": "interrupted", "error": "the process that watched the worker died"}
                self.check()
                time.sleep(POLL)
        except Stopped:
            runner.cancel(self.paths, job_id)
            self._confirm_gone(job_id)
            raise
        return self._judge(a, step, j)

    def _confirm_gone(self, job_id: str) -> None:
        for _ in range(100):
            if runner.job(self.paths, job_id)["status"] not in runner.ACTIVE:
                return
            time.sleep(0.2)
        raise RuntimeError("a cancelled worker is still running")

    def _judge(self, a: dict, step: dict, j: dict) -> dict:
        """Success needs more than a finished worker: the right model, the promised access and a check that passed."""
        route, status = a["route"], j["status"]
        base = {"observed_model": j.get("observed_model"), "exit_code": j.get("exit_code")}
        if status != "succeeded":
            outcome = job_states.schedule_outcome(status)
            return {**base, "outcome": outcome, "category": outcome if outcome == "interrupted" else j.get("error_category"), "error": j.get("error")}
        folder = run_dir(self.paths, self.xid, a["id"])
        text = self._result_text(j)
        (folder / "out").mkdir(parents=True, exist_ok=True)
        (folder / "out" / "result.txt").write_text(text, encoding="utf-8", newline="\n")
        os.chmod(folder / "out" / "result.txt", 0o600)
        if wrong := self._wrong_model(route, j.get("observed_model")):
            return {**base, "outcome": "failed", "category": "model_mismatch", "error": wrong}
        if step.get("write") and not j.get("write"):
            return {**base, "outcome": "failed", "category": "write_not_granted", "error": "the run was limited to reading, so the requested changes were not made"}
        return {**base, **self._checks(a, step, text, folder)}

    def _result_text(self, j: dict) -> str:
        handle, parts, offset = (j.get("result") or {}).get("handle"), [], 0
        while handle and offset is not None and offset < 2_000_000:
            r = runner.result(self.paths, handle, offset, runner.MAX_RESULT_READ)
            parts.append(r["content"])
            offset = r["next_offset"]
        return "".join(parts)

    def _wrong_model(self, route: dict, observed: str | None) -> str | None:
        prov = config.providers(self.paths).get(route["provider"]) or {}
        if not observed:
            return f"the worker did not report which model answered (wanted {route['model']})" if prov.get("locality") == "local" else None
        m = config.find_model(prov, route["model"]) or {"id": route["model"]}
        names = [m["id"], *(m.get("aliases") or [])]
        if prov.get("locality") == "local":
            return None if observed in names else f"asked for {m['id']}, answered by {observed}"
        ok = all(any(n.lower() in o.lower() or o.lower() in n.lower() for n in names) for o in observed.split(","))
        return None if ok else f"asked for {m['id']}, answered by {observed}"

    def _checks(self, a: dict, step: dict, text: str, folder: Path) -> dict:
        want, passed = step.get("success") or {}, {}
        before = read_json(folder / "before.json", {}) or {}
        if want.get("artifact"):
            root = Path(before["root"])
            f = root / want["artifact"]
            digest = sha256_file(f) if f.resolve().is_relative_to(root.resolve()) and not is_link(f) else None
            if digest is None or digest == before.get("artifact"):
                return {"outcome": "failed", "category": "check_failed", "error": f"the file '{want['artifact']}' was not {'changed' if digest else 'created'} by this step"}
            passed["artifact"] = {"path": want["artifact"], "sha256": digest}
        if want.get("result_json_schema") is not None:
            body = text.strip()
            if body.startswith("```"):
                body = body.split("\n", 1)[-1].rsplit("```", 1)[0]
            try:
                jsonschema.Draft202012Validator(want["result_json_schema"]).validate(json.loads(body))
            except (ValueError, jsonschema.ValidationError, jsonschema.SchemaError) as e:
                return {"outcome": "failed", "category": "check_failed", "error": f"the answer does not have the required form: {getattr(e, 'message', str(e))[:200]}"}
            passed["result_json_schema"] = True
        if want.get("verify_profile"):
            r = self._child(a, {"kind": "verify", "profile": want["verify_profile"], "id": step["id"]}, {"cwd": before["root"], "root": before["root"]}, resource_step=step)
            return {**r, "verification": {**passed, **(r.get("verification") or {})}}
        return {"outcome": "succeeded", "verification": passed} if passed else {"outcome": "completed_unverified"}

    # ---- steps Atlas runs itself: a child process that can outlive this host

    def _child(self, a: dict, step: dict, where: dict, resource_step: dict | None = None) -> dict:
        folder = run_dir(self.paths, self.xid, a["id"])
        cls, _ = admission.step_class(self.definition, resource_step or step, None, {})
        spec = {**{k: step[k] for k in ("kind", "agent", "task", "profile", "scenario", "params", "max_repairs") if k in step}, **where,
                **({"task": step["task"] + self._inputs(step)} if step.get("task") else {}), "attempt": a["id"],
                "timeout": self._remaining(step), "job_timeout": step.get("timeout_seconds"), "build_held": "build" in resources.HOLDS[cls]}
        if step["kind"] == "command":
            from . import definitions
            entry = definitions.load_commands(self.paths).get(step["command"])
            if entry is None:
                return {"outcome": "failed", "category": "invalid", "error": f"command '{step['command']}' is not registered"}
            approved = (self.row["definition"].get("_commands") or {}).get(step["command"])
            if approved != definitions.command_digest(entry):
                return {"outcome": "failed", "category": "configuration_changed", "error": f"command '{step['command']}' was changed after it was approved"}
            spec |= {"command": entry, "timeout": min(spec["timeout"], step.get("timeout_seconds") or entry.get("timeout_seconds", 600))}
        for old in ("started.json", "result.json"):
            (folder / old).unlink(missing_ok=True)
        write_json(folder / "spec.json", spec)
        with open(folder / "child.err", "ab") as err:
            proc = subprocess.Popen([sys.executable, "-P", "-m", "atlas_core.sched.work", str(folder)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err,
                                    env=child_env(self.paths), cwd=str(self.paths.root), close_fds=True,
                                    **platforms.passed([fh.fileno() for fh in self.locks]), **platforms.apart())
        try:
            start = next((t for t in (owned.process_started(proc.pid) or time.sleep(0.5) for _ in range(5)) if t), None)
            if start is None:                      # it could not be recognised later, so it must not begin
                return {"outcome": "failed", "category": "coordination_unavailable", "error": "the system did not report the new process"}
            self.move("verifying" if step["kind"] == "verify" else "running")
            self.store.update_attempt(a["id"], self.fence, phase="verifying" if step["kind"] == "verify" else "running", child_pgid=proc.pid, child_start=start)
            proc.stdin.write(b"go\n")
        finally:
            try:
                proc.stdin.close()                 # without "go" the child ends and nothing has run
            except OSError:
                pass
        threading.Thread(target=proc.wait, daemon=True).start()      # never leave a zombie: it would look alive
        return self._follow_child(a, proc.pid, start, spec["timeout"])

    def _follow_child(self, a: dict, pid: int, start: str | None, limit: float) -> dict:
        folder, end = run_dir(self.paths, self.xid, a["id"]), time.monotonic() + limit + 30
        try:
            while owned.same_process(pid, start):
                self.check()
                if time.monotonic() > end:
                    raise Stopped("timed_out", "the step reached its time limit")
                time.sleep(POLL)
        except Stopped as e:
            self._stop_child(a, pid, start)
            if e.outcome == "timed_out" and time.monotonic() <= self.deadline:
                return {"outcome": "timed_out", "category": "timeout", "error": str(e)}
            raise
        res = read_json(folder / "result.json")
        if isinstance(res, dict) and res.get("outcome"):
            if res["outcome"] == "interrupted":
                self._stop_jobs(a)                 # its worker may have outlived it, and a retry must not run beside it
            return res
        if not (folder / "started.json").exists():
            return {"outcome": "failed", "category": "provider_unavailable", "error": "the step was not started"}
        self._stop_jobs(a)
        return {"outcome": "interrupted", "category": "interrupted", "error": "the step ended without a result"}

    def _stop_child(self, a: dict, pid: int, start: str | None) -> None:
        if owned.same_process(pid, start):
            owned.kill_group(pid, grace=STOP_GRACE)
        self._stop_jobs(a)

    def _stop_jobs(self, a: dict) -> None:
        """Workers started by a verified loop."""
        for n in range(8):
            j = runner.find_job(self.paths, f"{a['id']}.{n}")
            if j is None:
                break
            if j["status"] in runner.ACTIVE:
                runner.cancel(self.paths, j["job_id"])
                self._confirm_gone(j["job_id"])

    # ---- picking up what an earlier host left

    def _resume(self, a: dict, step: dict) -> dict:
        nothing = {"outcome": "failed", "category": "provider_unavailable", "error": "the scheduler stopped before this step was launched"}
        if a["child_pgid"]:
            spec = read_json(run_dir(self.paths, self.xid, a["id"]) / "spec.json", {}) or {}
            left = spec.get("timeout", MAX_RUNTIME) - (self.store._now() - a["started_at"])
            return self._follow_child(a, a["child_pgid"], a["child_start"], max(1, left))
        if step["kind"] == "agent":
            j = runner.find_job(self.paths, a["id"])
            if j is None:
                return nothing
            self.store.update_attempt(a["id"], self.fence, phase="running", job_id=j["job_id"])
            return self._follow_job(a, step, j["job_id"])
        return nothing


def main(argv: list[str]) -> int:
    paths = AtlasPaths.from_env()
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    Host(paths, argv[0], int(argv[1]) if len(argv) > 1 else None).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
