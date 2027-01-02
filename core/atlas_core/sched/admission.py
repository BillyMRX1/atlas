"""May the next step of an execution start now, and on which route? Used by the daemon before it starts a host and
by the host before each further step. Reads live facts; changes nothing except using up an owner's grant."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .. import config, coordination, resolver, workers
from ..paths import AtlasPaths
from . import approvals, planning, quota, records, resources, routing
from .store import Store

WAIT_STATE = {"wait_resources": "waiting_resources", "wait_quota": "waiting_quota", "wait_approval": "waiting_approval"}
RECHECK = {"waiting_resources": 15, "waiting_quota": 120, "waiting_approval": 0}


@dataclass(frozen=True)
class Decision:
    """action: "run", "wait" (with the waiting state) or "fail"."""
    action: str
    step: dict | None = None
    state: str | None = None
    reason: str = ""
    category: str = ""
    route: dict | None = None
    cls: str = "light"
    considered: list = field(default_factory=list)
    retry_at: int | None = None


def outcomes(attempts: list[dict]) -> dict[str, str]:
    """Latest outcome of each step that is finished for good (retries in progress are not)."""
    last: dict[str, str] = {}
    for a in attempts:
        if a["phase"] == "done" and a["outcome"] not in ("not_started", "retry"):
            last[a["step_id"]] = a["outcome"]
        elif a["phase"] != "done" or a["outcome"] == "retry":
            last.pop(a["step_id"], None)
    return last


def scheduler_settings(paths: AtlasPaths) -> dict:
    """config/scheduler.yaml, or nothing."""
    return config.load_validated(paths, "scheduler", paths.config / "scheduler.yaml", {"schema_version": 1})


def unattended_refusal(settings: dict, pid: str, prov: dict) -> str | None:
    """A cloud harness that is fine while the owner watches is not automatically fine at night: its own sandbox may,
    for example, still let it read every file of the owner (measured for Codex). So each one needs a separate yes."""
    if prov.get("locality") == "local" or pid in (settings.get("unattended_cloud") or []):
        return None
    return f"cloud provider '{pid}' is not released for unattended runs (unattended_cloud in config/scheduler.yaml)"


def step_class(definition: dict, step: dict, route: dict | None, providers: dict) -> tuple[str, dict]:
    """Resource class and wishes of a step. Work on the local model always counts as local_llm, whatever was declared."""
    wants = {**(definition.get("resources") or {}), **(step.get("resources") or {})}
    cls = wants.get("class", "light")
    if cls == "light" and route and (providers.get(route["provider"]) or {}).get("locality") == "local":
        cls = "local_llm"
    return cls, wants


QUEUE_AFTER = 60          # seconds


class Admission:
    """Live facts behind the pure rules. Sources can be replaced in tests."""

    def __init__(self, paths: AtlasPaths, store: Store, *, gate: resources.Gate | None = None, quota_source=None, clock=None):
        self.paths, self.store = paths, store
        self.settings = scheduler_settings(paths)
        self.gate = gate or resources.Gate(self.settings.get("resources"), paths.root)
        self.quota_source = quota_source or quota.OpenUsage()
        self.clock = clock or store._clock
        self._quota: tuple[int, list] | None = None

    def available(self, pid: str, prov: dict, waited: int = 0) -> dict:
        """{"state": ready | busy | down | refused, "detail"} for one provider, without starting anything.
        A run that has waited a while may start although the model is in use: it then takes its place in the model's own queue."""
        if why := unattended_refusal(self.settings, pid, prov):
            return {"state": "refused", "detail": why}
        if not prov.get("delegation_authorized"):
            return {"state": "refused", "detail": f"provider '{pid}' is not authorized for delegated runs"}
        if prov.get("isolation") not in workers.SANDBOXED and not config.policy(self.paths)["allow_unsandboxed_cloud_runs"]:
            return {"state": "refused", "detail": f"provider '{pid}' has no sandbox and the owner's policy requires one"}
        if not resolver.binary_path(prov.get("executor")):
            return {"state": "down", "detail": f"the program for '{pid}' is not installed"}
        if prov.get("locality") != "local":
            return {"state": "ready", "detail": ""}
        name = coordination.local_resource(prov.get("endpoint"))
        if name and (hold := coordination.active_hold(name)):
            return {"state": "busy", "detail": f"the local model is reserved: {hold.get('reason')}"}
        if name and waited < QUEUE_AFTER and any(r["resource"] == name and (r["in_use"] or r["waiting"]) for r in coordination.status()):
            return {"state": "busy", "detail": "the local model is in use"}
        if prov.get("endpoint"):
            if not resolver.probe_provider(prov)["healthy"]:
                return {"state": "down", "detail": "the local model server does not answer"}
        return {"state": "ready", "detail": ""}

    def readings(self, now: int) -> list[quota.Reading]:
        """Quota readings, read at most once a minute. A problem means no readings, which counts as unknown."""
        if self._quota is None or now - self._quota[0] >= 60:
            rows, _ = self.quota_source.read(now)
            self._quota = (now, rows)
            records.save_readings(self.store._db, [{k: getattr(r, k) for k in ("account_ref", "pool", "remaining", "resets_at", "fetched_at", "expires_at", "status")}
                                                   for r in rows], now)
        return self._quota[1]

    def route(self, execution: dict, step: dict, now: int) -> routing.Choice:
        providers, ex = config.providers(self.paths), step["execution"]
        quotas, approved = {}, set()
        accounts = (self.settings.get("quota") or {}).get("accounts") or {}
        for i, r in enumerate(ex["routes"]):
            if r.get("quota"):
                m = config.find_model(providers.get(r["provider"]) or {}, r["model"])
                quotas[i] = quota.evaluate(self.readings(now), provider=r["provider"], model=m["id"] if m else r["model"],
                                           min_remaining=r["quota"]["min_remaining"], accounts=accounts)
            if r.get("requires_approval") and approvals.approved(self.paths, self.store, execution, step, i, now):
                approved.add(i)
        waited = now - int(execution.get("created_at") or now)
        live = {p: self.available(p, providers[p], waited) for p in {r["provider"] for r in ex["routes"]} if p in providers}
        return routing.choose(ex, providers, availability=live, quota=quotas, approved=frozenset(approved))

    def decide(self, execution: dict, *, steady: bool = True) -> Decision:
        """`steady`: the Mac must have been quiet for a while (the daemon watches this; a host asks only about now)."""
        now, definition = int(self.clock()), execution["definition"]
        step, _ = planning.step_order(definition["work"], outcomes(self.store.attempts(execution["id"])))
        if step is None:
            return Decision("run", reason="nothing left to start")
        if gate := coordination.maintenance_gate_active():
            return Decision("wait", step, "waiting_resources",
                            f"Atlas runtime maintenance is in progress ({gate.get('reason') or 'upgrade'})")
        if step["kind"] == "approval":
            if approvals.approved(self.paths, self.store, execution, step, None, now):
                return Decision("run", step, reason="approved by the owner")
            return Decision("wait", step, "waiting_approval", step["message"])
        choice = None
        if step["kind"] in ("agent", "agent_verified"):
            choice = self.route(execution, step, now)
            if choice.action == "fail":
                return Decision("fail", step, reason=choice.reason, category="no_route", considered=choice.considered)
            if choice.action != "run":
                return Decision("wait", step, WAIT_STATE[choice.action], choice.reason, route=choice.route, considered=choice.considered, retry_at=choice.retry_at)
        providers = config.providers(self.paths)
        cls, wants = step_class(definition, step, choice.route if choice else None, providers)
        llm = next((coordination.local_resource(p.get("endpoint")) for p in providers.values() if p.get("locality") == "local" and p.get("endpoint")), None)
        why = resources.held(cls, llm if cls in ("local_llm", "gpu_exclusive") else None)
        if why is None:
            if steady:
                why = self.gate.check(cls, float(now), wants)
            else:
                blockers = resources.blockers(cls, resources.read(self.paths.root, float(now)), resources.settings(self.settings.get("resources")), wants)
                why = blockers[0] if blockers else None
        base = dict(step=step, route=choice.route if choice else None, cls=cls, considered=choice.considered if choice else [])
        if why:
            return Decision("wait", state="waiting_resources", reason=why, **base)
        return Decision("run", reason=choice.reason if choice else "", **base)


def project_root(paths: AtlasPaths, definition: dict) -> tuple[Path, Path]:
    """(project root, working folder) from the registry as it is now. Raises ValueError when it is not allowed."""
    from .. import policy
    from ..paths import canonical, resolve_user_path, safe_join
    proj = next((p for p in config.projects(paths) if p["id"] == definition["project"]), None)
    if proj is None:
        raise ValueError(f"project '{definition['project']}' is not registered")
    root = canonical(resolve_user_path(proj["path"], paths.home))
    cwd = canonical(safe_join(root, definition["subdir"])) if definition.get("subdir") else root
    found, why = policy.authorize_workspace(paths, cwd, need_write=False)
    if found is None:
        raise ValueError(why)
    if found["id"] != definition["project"]:
        raise ValueError(f"{cwd} belongs to project '{found['id']}', not '{definition['project']}'")
    if not cwd.is_dir():
        raise ValueError(f"{cwd} is not a folder")
    return root, cwd
