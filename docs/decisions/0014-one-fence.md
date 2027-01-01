# 0014 One description of a sandbox, one backend for each system

**State:** accepted. **Kind:** new. **Date recorded:** 2026-12-31. **Replaces:** the consequence of [0007](0007-fail-closed-workers.md) for Linux; its rule stays.

**Context.** macOS confines a worker with rules that the kernel matches against every path. Linux and Windows have no such rules. They have namespaces and mounts, or containers for apps and access lists.

**Problem.** Three engines would drift apart, and a rule would be forgotten in one of them. One engine with the least of all three would weaken macOS.

**Options.** A container program on every system; three engines; or one engine that asks one backend for each system to keep the same list of demands.

**Decision.** Policy and the harness adapter decide as before. For Linux and Windows they fill in one `fence.Fence`: what may be read, written, what is closed, and the one model port. A backend keeps every field or raises `SandboxUnavailable`. `bubble` does it on Linux with bubblewrap. On Windows `winfence.prepare` turns a `Fence` into one folder (the area) with copies and a description; `cage` starts the program from it in an AppContainer and a job object whose name is the mark of the run; `winjob` finds and ends the processes of a mark. No second engine: `owned`, `runner` and `vsandbox` ask `platforms` and call the same functions. The Windows backend is on where `platforms.appcontainer_trial` passes on this computer, no longer switched off. Over SSH, and in a service, the container gets a few rights to that invisible session, taken back at the end; the job of the run closes the windows of other programs and the clipboard. A program that Node starts in the container sends its output through files instead of pipes, because a container allows no pipe and no `nul`. On Linux Codex brings its own isolation, and Atlas proves it before every run. macOS keeps its rules.

A mount cannot refuse a name that does not exist yet, such as `.git/hooks/x` in a new folder. So a writing worker changes a copy at the project's own path, and `staging.apply` brings the allowed changes back after every process has ended and before the project is free. A worker that only reads gets a copy too, because Atlas never changes rights of user folders. A deny entry does nothing to a container (tried), so a read-only folder in the copy gets rights without inheritance.

A sandbox without any network still needs its model. `relay` joins the two sides through one socket file, for one port.

**Why.** Bubblewrap needs no administrator, no service and no image, and is made for this. A container program needs all three. The copy is the only way that keeps the rule by name; it also makes a stopped worker harmless.

**Consequences.** On Linux a change of a worker is seen in the project only at its end. If a file changed there meanwhile, the project wins and the job says so. Large projects cost time and space for the copy. There is no filter for system calls on Linux yet. A cloud tool is a worker only on systems named in its `systems`, because it brings its own isolation that somebody must have tried there.

**Compatibility.** macOS: none. Linux: `atlas run` and `atlas verify` start where `atlas doctor --system` says that bubblewrap was tried and closes everything.

**Checked by.** `tests/test_bubble.py`, `tests/test_staging.py`, `tests/test_linux_worker.py`, `tests/test_linux_checks.py`, `tests/test_cage.py`, `tests/test_parity.py`, `tests/test_winfence.py`, `tests/test_windows_worker.py`, `tests/test_windows_checks.py`, `tests/test_real_pi.py`, `tests/test_real_loop.py`.
