# Where to change what

Find your task, read only its section. **Module** is where the change goes; **Call** is what already exists and must be used; **Not here** names the usual mistake. `python3 dev/check.py` and `tests/test_change_guide.py` keep files, names and tests on this page true.

Paths are below `core/atlas_core/` unless they start with another folder.

| | | |
|---|---|---|
| [1 Worker harness](#1-a-worker-harness) | [10 Approval requirement](#10-an-approval-requirement) | [19 Secret redaction](#19-secret-redaction) |
| [2 Local provider](#2-a-local-provider) | [11 Contribution metric](#11-a-contribution-metric) | [20 Configuration option](#20-a-configuration-option) |
| [3 Remote provider](#3-a-remote-provider) | [12 Verification condition](#12-a-verification-condition) | [21 Optional module](#21-an-optional-module) |
| [4 CLI command](#4-a-cli-command) | [13 Correction strategy](#13-a-correction-strategy) | [22 Data format](#22-a-persistent-data-format) |
| [5 MCP tool](#5-an-mcp-tool) | [14 Scheduler capability](#14-a-scheduler-capability) | [23 Public interface](#23-a-public-interface) |
| [6 Web page operation](#6-a-web-page-operation) | [15 Continuity feature](#15-a-continuity-feature) | [24 Installation support](#24-installation-support) |
| [7 Agent capability](#7-an-agent-capability) | [16 Platform capability](#16-a-platform-capability) | [25 Release data](#25-release-data) |
| [8 Skill capability](#8-a-skill-capability) | [17 Ending processes](#17-ending-processes) | [26 Coding tool to connect](#26-a-coding-tool-to-connect) |
| [9 Permission rule](#9-a-permission-rule) | [18 File locking](#18-file-locking) | |

## 1 A worker harness

- **Module:** a new `workers/<name>.py` with `ADAPTER`, one entry in `workers.HARNESSES`, one provider in `defaults/providers.yaml`. Three files.
- **Existing:** `core/atlas_core/workers/claude.py` is the shortest real one; the contract is `workers.contract.Adapter`.
- **Call:** `workers.contract.json_lines`, `workers.contract.answer`, `owned.kill_group`.
- **Tests:** `tests/test_worker_adapters.py`, `tests/fixtures/synthetic_harness.py`
- **Documents:** [providers.md](../providers.md), [compatibility.md](../compatibility.md)
- **Not here:** `runner`. If the engine must change, the contract lacks something: extend the contract.
- **Limits:** state isolation as verified, never as hoped. Off by default. Report which model answered, or say that it cannot be told.

## 2 A local provider

- **Module:** usually none. A server with the OpenAI interface is an entry in the user's `config/providers.yaml`.
- **Existing:** probing in `resolver.probe_endpoint`, the address rule in `config.local_endpoint`.
- **Call:** `config.providers`, `resolver.probe_provider`
- **Tests:** `tests/test_provider_servers_25d.py`
- **Documents:** [providers.md](../providers.md)
- **Not here:** no `if name == "ollama"` anywhere. A server that needs special treatment gets a documented recipe first.
- **Limits:** only this machine's address; the sandbox opens exactly that port.

## 3 A remote provider

- **Module:** `defaults/providers.yaml` if an existing harness reaches it; otherwise section 1.
- **Existing:** authorization and fallback rules in `resolver.delegation` and `resolver.resolve`.
- **Call:** `resolver.delegation`, `restrictions.refusal`
- **Tests:** `tests/test_worker_policy.py`, `tests/test_delegation.py`
- **Documents:** [providers.md](../providers.md), [security-model.md](../security-model.md)
- **Not here:** no second choice of provider in `runner` or a front door. Atlas never falls back quietly to a paid service.
- **Limits:** `delegation_authorized: false` in what ships. Keys are references, never values.

## 4 A CLI command

- **Module:** `cli.py` (parser in `cli.build`, one `cmd_…` function); schedules in `cli_schedule.py`. The work is an operation in `api.py`.
- **Existing:** `cli.cmd_contribution` for subcommands.
- **Call:** `errors.operation` around the operation, `_named_json` and `_named_text` in the same file for files that the user names.
- **Tests:** `tests/test_cli_files.py`, `tests/test_companion_interface.py`
- **Documents:** the page of its topic, `CHANGELOG.md`; then `python3 dev/check.py --write-interface`
- **Not here:** no rule, no default and no reading of settings in the command. Support `--json`.
- **Limits:** approving by a person needs a terminal; do not imitate one.

## 5 An MCP tool

- **Module:** `gateway._register_atlas_tools` in `core/atlas_core/gateway.py`; the operation is in `api` or `sched.service`.
- **Existing:** `atlas_resolve` is a small one that reads; `atlas_stage_agent` stages a change.
- **Call:** `_api("operation", …)` in the same file, which translates errors.
- **Tests:** `tests/test_gateway.py`, `tests/test_mcp_authorization.py`
- **Documents:** [mcp.md](../mcp.md); then `python3 dev/check.py --write-interface`
- **Not here:** a permission check inside the tool. The middleware asks `policy.authorize_tool` for all of them.
- **Limits:** a tool may stage but not approve. Structured answers are masked by the same rules as text (`redact.redact_like_text`).

## 6 A web page operation

- **Module:** the tables `R` and `M` in `gui_server.build_app`, or `gui_scheduler.routes`; the page is in `gui/static/app.js`.
- **Existing:** `/api/skills/import` stages a change.
- **Call:** the operation that the command line already uses.
- **Tests:** `tests/test_gui_security.py`, `tests/test_gui_e2e.py`
- **Documents:** the page of its topic
- **Not here:** a route that reads files or decides. Everything that changes something is a POST in `M`.
- **Limits:** this machine only; session, host check and origin check stay as they are.

## 7 An agent capability

- **Module:** `schemas/agent-profile.schema.json` for a new field, `agents.validate_dir` for what a schema cannot say.
- **Existing:** `restrictions.report` shows which harness can keep a demand.
- **Call:** `agents.get_agent`, `agents.plan_apply`
- **Tests:** `tests/test_core.py`, `tests/test_delegation.py`, `tests/test_dependencies.py`
- **Documents:** [agents.md](../agents.md), [customization.md](../customization.md), `templates/agent`
- **Not here:** reading the field straight from YAML elsewhere. Old profiles must stay valid: a new field is optional.
- **Limits:** a change of an active agent is staged and approved. A demand that a harness cannot keep is refused, not ignored.

## 8 A skill capability

- **Module:** `skills.check_skill_dir`; what a worker receives: `delivery.collect`, `context_bundle.py`.
- **Existing:** approved versions of shared skills in `dependencies.py`.
- **Call:** `skills.get_skill`, `dependencies.approved`, `fsutil.sha256_tree`
- **Tests:** `tests/test_progressive_context.py`, `tests/test_delivery.py`, `tests/test_dependencies.py`
- **Documents:** [skills.md](../skills.md)
- **Not here:** copying skill files without `dependencies`; a worker gets the content that was approved with the agent.
- **Limits:** the digest covers every file. A change of it makes all approvals invalid: see section 22.

## 9 A permission rule

- **Module:** `policy.py`; for sessions `worker_policy.py`; for paths `config.is_protected`.
- **Existing:** `policy.authorize_tool`, `policy.closed_inside`
- **Call:** return a `policy.Decision` with a reason that a person understands.
- **Tests:** `tests/test_mcp_authorization.py`, `tests/test_project_permissions.py`, `tests/test_security_boundaries.py`
- **Documents:** [security-model.md](../security-model.md), [configuration.md](../configuration.md)
- **Not here:** front doors, `runner`, adapters. Compare paths only after `paths.canonical`.
- **Limits:** deny wins. A home may tighten; looser needs approval (`config.policy_loosenings`). Test what is denied, not only what is allowed.

## 10 An approval requirement

- **Module:** `policy.approval_reasons`; for schedules `sched.definitions.approval_reasons`.
- **Existing:** `changes.apply` refuses without an approval of that exact plan.
- **Call:** `changes.stage` with the reasons.
- **Tests:** `tests/test_nested_and_approval.py`, `tests/test_sched_approvals.py`
- **Documents:** [security-model.md](../security-model.md)
- **Not here:** a yes/no question in the command line. The approval belongs to the content, by digest.
- **Limits:** no way around for tools, tests or "trusted" callers.

## 11 A contribution metric

- **Module:** `contribution.py`: a section function that `contribution.summarize` puts into the report, and a line in `contribution.render_cli` or `contribution.render_markdown`.
- **Existing:** `_execution`, `_deliverables`, `_ownership`, `_coverage` in that file.
- **Call:** the folded tasks. Only `_apply_event` interprets events.
- **Tests:** `tests/test_contribution.py`, `tests/test_contribution_25b2.py`, `tests/test_contribution_binding_25d.py`, `tests/test_contribution_evidence.py`
- **Documents:** the docstring of the module defines the terms
- **Not here:** sums in the command line or the gateway. A process that ended well is not accepted work.
- **Limits:** unknown stays unknown (`None`), never zero and never estimated. Keys of the report stay. For a benchmark, quote the strict measure.

## 12 A verification condition

- **Module:** `verify_loop.py` for the result of a command (a parser), `verification.py` for the evidence of a task (`verification.check_criteria`).
- **Existing:** `verify_loop.parse_junit_xml`, `verification.check_tests`
- **Call:** `verify_loop.run_profile`; the command runs in `vsandbox`.
- **Tests:** `tests/test_verify_loop.py`, `tests/test_verification.py`, `tests/test_holdout.py`
- **Documents:** [configuration.md](../configuration.md), `defaults/verify_profiles.yaml`
- **Not here:** trusting an exit code where a report exists, or the worker's own words.
- **Limits:** no report, no tests or an unreadable result is a failure. Test exactly these three.

## 13 A correction strategy

- **Module:** `verify_loop.run_loop`; how often: `correction.RetryBudget`; advice after one run: `compact.escalation_advice`.
- **Existing:** `verify_loop.repair_brief` writes the task of a correction.
- **Call:** `verify_loop.snapshot_diff` to see what the worker changed.
- **Tests:** `tests/test_correction.py`, `tests/test_retry_25d.py`, `tests/test_durable_retry_25b2.py`
- **Documents:** [providers.md](../providers.md)
- **Not here:** a second loop in `runner` or the scheduler. The scheduler's repetition after a failure of the service is `sched.planning`.
- **Limits:** nothing with an effect outside is repeated by itself. Weakened tests end the loop.

## 14 A scheduler capability

- **Module:** a time rule in `sched.triggers`, a decision in `sched.planning`, a precondition in `sched.admission`, a built-in command in `sched.builtin_commands`, an operation in `sched.service`.
- **Existing:** `sched.planning` is pure: data in, decision out.
- **Call:** `sched.definitions.problems` for validation, `runner.start` through `sched.host`.
- **Tests:** `tests/test_sched_planning.py`, `tests/test_sched_kinds.py`, `tests/test_sched_recovery.py`
- **Documents:** [scheduling.md](../scheduling.md), `schemas/schedule.schema.json`
- **Not here:** clocks inside `sched.planning`, or a start of processes outside `sched.host`.
- **Limits:** what runs is the approved digest. After a crash an uncertain step is not repeated by itself.

## 15 A Continuity feature

- **Module:** an operation in `continuity.py`; who may write: `continuity_lease.py`; what `.ai/tasks.json` may hold: `continuity_tasks.py`.
- **Existing:** `continuity.checkpoint`, `continuity.transfer`, `continuity.resume`
- **Call:** `continuity_lease.require_lease_auth` before each write, `continuity_tasks.write_doc`.
- **Tests:** `tests/test_continuity.py`, `tests/test_continuity_25b.py`, `tests/test_continuity_mcp.py`
- **Documents:** [continuity.md](../continuity.md)
- **Not here:** `handoff.py`, which is the plain file for everybody. `runner` may only record a finished run.
- **Limits:** off by default, and then nothing is written. The file is information, never authorization; the secret of a lease never goes into it.

## 16 A platform capability

- **Module:** `platforms.py`: one function with an answer for macOS, Linux and Windows. Services: `sched.serviceplan`, `sched.launchagent`. Sandbox: `fence.py` says what must hold, `bubble.py` (Linux) and `cage.py` (Windows) keep it, `staging.py` brings changes back.
- **Existing:** `platforms.memory`, `platforms.make_link`
- **Call:** ask what the system can do, not what it is called. A new demand on the sandbox is a new field of `Fence` that every backend keeps or refuses.
- **Tests:** `tests/test_platforms_25d.py`, `tests/portable`, `tests/platform_simulation.py`
- **Documents:** [platforms.md](../platforms.md)
- **Not here:** `sys.platform` or `os.name` in another module.
- **Limits:** `platforms.sandbox_refusal` decides about workers. It changes only with an equal kernel limit that was tested on the real system. Unknown is said to be unknown.

## 17 Ending processes

- **Module:** `owned.py`
- **Existing:** `owned.kill_group`, `owned.stop_child`, `owned.end_group`, `owned.keep`
- **Call:** `owned.same_process` before a signal to a process that you did not just start.
- **Tests:** `tests/test_owned_processes.py`, `tests/test_runner_recovery.py`
- **Documents:** [security-model.md](../security-model.md)
- **Not here:** `os.kill` elsewhere, or a search by name.
- **Limits:** only processes with proof that Atlas started them. A number alone is no proof.

## 18 File locking

- **Module:** `platforms.py` for the system call, `fsutil.file_lock` for a lock file, `coordination.py` for what all homes share.
- **Existing:** `platforms.locked`, `coordination.lock_project`
- **Call:** `with fsutil.file_lock(path):` in most cases.
- **Tests:** `tests/test_coordination.py`, `tests/test_sched_store_races.py`
- **Documents:** [platforms.md](../platforms.md)
- **Not here:** `fcntl` elsewhere; files such as `x.lock` whose mere existence means locked.
- **Limits:** the kernel frees the lock when its holder dies. Never judge a lock by age.

## 19 Secret redaction

- **Module:** `redact.py`: a shape in one table, used for masking and for refusing.
- **Existing:** `redact.redact`, `redact.holds_credential`, `redact.redact_values` for known values.
- **Call:** at the place where text leaves Atlas or is stored.
- **Tests:** `tests/test_security_25c2.py`, `tests/test_security_25b.py`, `tests/test_job_states.py`
- **Documents:** [security-model.md](../security-model.md)
- **Not here:** another regular expression in the module that found the leak.
- **Limits:** test a real shape and harmless text that resembles it. Build the example from parts, so that no key-like text is committed.

## 20 A configuration option

- **Module:** `defaults/policy.yaml` for the value, `schemas/policy.schema.json` for the form. `config.policy` merges by itself.
- **Existing:** if a larger value is less safe, `config.policy_loosenings` must know it.
- **Call:** `config.policy(paths)["name"]`
- **Tests:** `tests/test_core.py`, `tests/test_security_boundaries.py`
- **Documents:** [configuration.md](../configuration.md)
- **Not here:** the default again in the code (`.get("name", 5)`), an environment variable, or a reading of YAML.
- **Limits:** homes without the option keep working. A wrong value is an error, not ignored.

## 21 An optional module

- **Module:** its own file or folder, and a group with `optional = true` in `dev/architecture.toml`.
- **Existing:** `codereview.py` is a small one.
- **Call:** `from . import name` inside the operation that uses it.
- **Tests:** `tests/test_optional_parts.py`, `tests/test_architecture.py`
- **Documents:** [extensions.md](../extensions.md), [reuse-and-extension.md](reuse-and-extension.md)
- **Not here:** an import at the top of `api` or `cli`; `except ImportError: pass`.
- **Limits:** off until turned on. If it is missing, whoever asks for it is told.

## 22 A persistent data format

- **Module:** the owner of the file: `runner` (jobs), `sched.store` with `schemas/scheduler-store.sql`, `contribution_ledger`, `continuity_tasks`, `home` (the version of the home).
- **Existing:** `home.require` refuses a newer home.
- **Call:** `fsutil.write_json`, `fsutil.read_json`
- **Tests:** `tests/test_compatibility_25b.py`, `tests/test_home.py`, `tests/test_sched_store.py`
- **Documents:** [upgrading.md](../upgrading.md), [releasing.md](../releasing.md), a [decision](../decisions/README.md)
- **Not here:** a silent change of meaning. Add a field; read files without it; never reuse a name.
- **Limits:** a test opens a file written by the last release. Say what an older Atlas does with the new file.

## 23 A public interface

- **Module:** `api.py` with `errors.operation`; the promise is recorded in `dev/interface.json`.
- **Existing:** what others may rely on: [maintaining.md](../maintaining.md), [companion-programs.md](../companion-programs.md).
- **Call:** `python3 dev/check.py --write-interface` after a wanted change.
- **Tests:** `tests/test_architecture.py`, `tests/test_companion_interface.py`
- **Documents:** `CHANGELOG.md` with what to do instead
- **Not here:** a new required parameter. Give it a default that behaves as before.
- **Limits:** error codes and exit codes are part of it.

## 24 Installation support

- **Module:** `scripts/install.py` for the installer (`install.sh` and `install.cmd` only find a Python), `api.setup_state` and `selfcheck.py` for what happens after it, `release.py` for managed versions, `upgrade*.py` for release discovery, trust checks and transactional self-upgrades, `pyproject.toml` for what is packed, `paths.py` for where it is found.
- **Existing:** `release.install`, `release.install_archive`, `release.activate`, `release.rollback`, `upgrade.perform_upgrade`
- **Call:** `paths.AtlasPaths`; no other module knows the layout.
- **Tests:** `tests/test_installer.py`, `tests/test_setup.py`, `tests/test_release.py`, `tests/test_upgrade.py`, `tests/test_upgrade_versions.py`, `tests/test_upgrade_trust.py`, `tests/test_upgrade_cli.py`, `tests/test_repository_boundary.py`, `tests/portable`; the workflow `tests` installs for real
- **Documents:** [installation.md](../installation.md), [upgrading.md](../upgrading.md), [uninstalling.md](../uninstalling.md)
- **Not here:** writing into the program's folder. A new top folder of the repository must be added to the sdist list and to the boundary test.
- **Limits:** a user's home and entries in other tools survive an update and a removal.

## 25 Release data

- **Module:** `pyproject.toml`, `core/atlas_core/__init__.py`, `uv.lock`, `CHANGELOG.md`: one version in all. After `uv lock`, make `scripts/constraints.txt` again.
- **Existing:** the steps in [releasing.md](../releasing.md).
- **Call:** `uv lock`, `uv build` from committed files.
- **Tests:** `tests/test_limits_and_versions.py`, `tests/test_documentation.py`
- **Documents:** [compatibility.md](../compatibility.md), only with versions that were tried
- **Not here:** a licence, a publication or a promotion to Stable. These are the owner's decisions.
- **Limits:** never replace a published version; make a new one.

## 26 A coding tool to connect

- **Module:** one file `integrations/adapters/<id>.yaml`, checked by `schemas/harness-adapter.schema.json`. This is about using Atlas *from* the tool; section 1 is about using the tool as a worker.
- **Existing:** `integrations/adapters/codex.yaml`
- **Call:** `harness.plan_install`, `harness.plan_uninstall`
- **Tests:** `tests/test_harness.py`
- **Documents:** [harnesses.md](../harnesses.md), [compatibility.md](../compatibility.md)
- **Not here:** code for one tool in `harness.py`, unless its form of entry is new.
- **Limits:** the user's own entries survive byte for byte. Everything goes through a staged change.
