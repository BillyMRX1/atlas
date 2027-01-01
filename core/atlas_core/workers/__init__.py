"""The programs that can run a delegated worker: one entry with facts here, one module with behaviour beside this file.

The rest of Atlas asks this table and never names a harness. To add one: an entry in HARNESSES, a module of the same name
with `ADAPTER` (see `contract.py`), and its provider in defaults/providers.yaml. Facts are what Atlas verified about the
program, not settings: a home can demand more, never claim more. This file imports nothing of Atlas, so that everything may import it.
"""
from __future__ import annotations

import importlib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .contract import Adapter

SANDBOXED = ("kernel_sandbox", "native_sandbox")        # what counts as a sandbox where one is required
PROJECT_ONLY = frozenset({"read_project_only", "write_project_only"})


@dataclass(frozen=True)
class Harness:
    binary: str
    isolation: str = "none"                 # what `isolation` of its providers must say; `none` is refused wherever a sandbox is required
    callers: Mapping[str, str] = field(default_factory=dict)       # caller label -> the provider that this caller means by default
    env_keep: tuple[str, ...] = ()          # variables of the user that it needs besides the common ones
    key_env: str = ""                       # the variable that carries the key of a local model server
    local_only: bool = False                # it reaches only a model server on this machine
    needs_model: bool = False               # it has no default model, so `inherit` cannot be honoured
    confined: bool = False                  # Atlas's own kernel sandbox surrounds it: folders inside the project can be closed to it
    project_only_on_demand: bool = False    # its own sandbox reads only the project, but only if the agent demands that
    without_tools: bool = False             # it can run with no tools at all
    keeps: Mapping[str, str] = field(default_factory=dict)         # limit -> how it is kept (restrictions.py explains the words)
    without_demand: Mapping[str, str] = field(default_factory=dict)       # the same for limits that nobody demanded, where that differs
    progress: bytes | None = None           # start of the output lines that only repeat what the finished message says again
    systems: tuple[str, ...] = ("macos",)   # where it was tested as a worker; elsewhere it is refused

    def project_only(self, demands: Collection[str]) -> bool:
        """The kernel lets this run read nothing of the user's outside the project."""
        return self.confined or self.project_only_on_demand and bool(PROJECT_ONLY & set(demands))


HARNESSES: dict[str, Harness] = {
    "claude": Harness(
        binary="claude", isolation="native_permissions", callers={"claude": "claude", "claude-code": "claude"}, env_keep=("CLAUDE_CONFIG_DIR",),
        keeps={"read_project_only": "harness", "write_project_only": "harness", "no_shell": "harness", "no_network": "harness", "no_mcp": "harness"}),
    "codex": Harness(
        binary="codex", isolation="native_sandbox", callers={"codex": "codex"}, env_keep=("CODEX_HOME",), project_only_on_demand=True,
        systems=("macos", "linux"),
        keeps={"read_project_only": "kernel", "write_project_only": "kernel", "no_shell": "none", "no_network": "kernel", "no_mcp": "harness"},
        # On macOS without the demand every file can be read, the shared temporary folder can be written, the provider's own
        # web search is offered; on Linux the project-only options are used for every run.
        without_demand={"read_project_only": "none", "write_project_only": "partly", "no_network": "partly"}),
    "antigravity": Harness(
        binary="agy", isolation="native_permissions", callers={"antigravity": "antigravity", "agy": "antigravity"}),
    "pi": Harness(
        binary="pi", isolation="kernel_sandbox", callers={"pi": "pi-local"}, key_env="ATLAS_LOCAL_LLM_KEY",
        systems=("macos", "linux", "windows"),
        local_only=True, needs_model=True, confined=True, without_tools=True, progress=b'{"type":"message_update"',
        keeps={"read_project_only": "kernel", "write_project_only": "kernel", "no_shell": "harness", "no_network": "kernel", "no_mcp": "harness"}),
}
UNKNOWN = Harness(binary="")


def facts(executor: str | None) -> Harness:
    """What is known about a harness; for a name that is not in the table, nothing."""
    return HARNESSES.get(executor or "", UNKNOWN)


def adapter(executor: str) -> Adapter:
    """The behaviour of a harness, loaded when a worker is started or its output is read."""
    if executor not in HARNESSES:
        raise KeyError(executor)
    return importlib.import_module(f"{__name__}.{executor}").ADAPTER


def caller_provider(caller: str | None) -> str | None:
    return next((h.callers[caller] for h in HARNESSES.values() if caller in h.callers), None)


def progressive_support(executor: str, demands: Collection[str] = ()) -> dict[str, Any]:
    """Whether a worker can be given its references as files to read when needed: only if a kernel keeps them read-only and unexecutable."""
    h = facts(executor)
    if h.project_only(demands):
        mode = "kernel_sandbox_readonly" if h.confined else "native_sandbox_readonly"
        return {"supported": True, "mode": mode, "verified": True,
                "reason": f"{'Atlas' if h.confined else executor.capitalize()}'s kernel sandbox gives read-only access to the job's context folder"}
    why = (f"{executor}'s project-only sandbox is not active for this run" if h.project_only_on_demand
           else f"executor '{executor}' has no verified read-only access to the job's context folder")
    return {"supported": False, "mode": "unsupported", "verified": False, "reason": why}
