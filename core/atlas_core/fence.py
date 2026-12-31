"""What must hold around a program that Atlas does not trust, said once for every system.

Who may read and write what is decided before (policy, the harness adapter, the verification profile). A `Fence` carries that
decision to the part that knows the system's own means: `bubble` on Linux, `cage` on Windows. macOS has its own rule language
and keeps its rules in sandbox/local-worker.sb and `vsandbox`. A backend must keep every field or raise `SandboxUnavailable`;
it never leaves one out quietly.

Always true, so not fields: nothing else of the user's is readable, no network except `model_port`, no other user's or run's
process can be reached, no more rights than the user has, and every process ends with the run.

The environment is not here: whoever starts the program passes a complete, minimal one. It may hold the key of a model server, and a command
line can be read by every user of the computer.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Fence:
    mark: str                                       # names this run's processes, see `owned`
    cwd: Path                                       # as the program sees it
    read: tuple[Path, ...] = ()                     # folders and files it may read and run
    write: tuple[Path, ...] = ()                    # existing folders it may also write
    shown_as: Mapping[Path, Path] = field(default_factory=dict)       # where it sees a folder or file -> what really lies there (a staged copy)
    writable_views: frozenset[Path] = frozenset()   # keys of `shown_as` that it may write
    closed: tuple[Path, ...] = ()                   # as it sees them: neither read nor written, though inside one of the above
    read_only: tuple[Path, ...] = ()                # as it sees them: not written, though inside one of the above
    model_port: int | None = None                   # the one server on this computer that it may reach, at 127.0.0.1
    programs: tuple[Path, ...] | None = None      # programs start only from the system's folders and these; None: from everywhere that can be read
