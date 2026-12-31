"""Which limits a harness really keeps for a worker, so that an agent can demand them (`required.restrictions`) before anything starts.

These are facts about how Atlas starts each program, found by letting a scripted model try to break them (docs/compatibility.md, "Limits of
each worker"). The facts themselves stand in `workers.HARNESSES`, beside everything else about each program. Atlas does not look for another provider if one does not do.
"""
from __future__ import annotations

from . import workers

# kernel: the operating system refuses. harness: the program does not offer the way, or refuses it itself.
# partly: with a known hole. none: nothing prevents it. unverified: not tested, so it counts as no.
KEEPS = ("kernel", "harness")
MEANING = {
    "read_project_only": "read no file of yours outside the project",
    "write_project_only": "change nothing outside the project, and nothing at all in a read-only run",
    "no_shell": "run no commands",
    "no_network": "reach no network address except its own model",
    "no_mcp": "use none of your MCP servers",
}


def report(executor: str, required: list[str]) -> list[dict]:
    """One row per limit: how this run keeps it. What nobody demanded and nothing keeps is said as well."""
    known = workers.facts(executor)
    return [{"id": name, "required": name in required, "kept_by": kept if name in required else known.without_demand.get(name, kept)}
            for name in dict.fromkeys([*MEANING, *required]) for kept in [known.keeps.get(name, "unverified")]]


def refusal(executor: str, required: list[str]) -> str | None:
    """Why a worker of this program may not start for an agent with these demands, else None."""
    bad = [f"{r['id']} ({r['kept_by']})" for r in report(executor, required) if r["required"] and r["kept_by"] not in KEEPS]
    return f"the agent requires limits that a {executor} worker does not reliably keep: {', '.join(bad)}" if bad else None


def able(providers: dict, required: list[str]) -> list[str]:
    return sorted(pid for pid, p in providers.items() if not refusal(p.get("executor", "none"), required))
