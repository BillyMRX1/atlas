# One owner for each rule

Each row is decided in one module. Others call it; a front door or an adapter may translate its answer, never decide again. `python3 dev/check.py` finds the common ways to get around an owner.

| Rule | Owner | Call | Tests |
|---|---|---|---|
| May this tool, folder or agent be used | `policy` | `policy.authorize_tool`, `policy.authorize_workspace`, `policy.authorize_agent_project` | `tests/test_mcp_authorization.py`, `tests/test_project_permissions.py` |
| What needs the owner's approval | `policy`, `sched.definitions` for schedules | `policy.approval_reasons`, `sched.definitions.approval_reasons` | `tests/test_nested_and_approval.py`, `tests/test_sched_approvals.py` |
| Staging, approving, applying, restoring | `changes` | `changes.stage`, `changes.apply` | `tests/test_core.py`, `tests/test_recovery.py` |
| Settings and their defaults | `config`, values in `defaults/` | `config.policy`, `config.providers`, `config.projects` | `tests/test_core.py`, `tests/test_provider_servers_25d.py` |
| Which looser settings count | `config` | `config.policy_loosenings` | `tests/test_security_boundaries.py` |
| Is an agent valid | `agents` | `agents.validate_dir` | `tests/test_core.py` |
| Is a skill valid, which files belong to it | `skills` | `skills.check_skill_dir` | `tests/test_core.py`, `tests/test_progressive_context.py` |
| Does an agent still match its approved skills | `dependencies` | `dependencies.status` | `tests/test_dependencies.py` |
| Which provider and model | `resolver`; what a session allows: `worker_policy` | `resolver.resolve`, `worker_policy.effective_policy` | `tests/test_worker_policy.py`, `tests/test_runner.py` |
| Can this provider run now | `resolver` | `resolver.delegation`, `resolver.probe_provider` | `tests/test_provider_servers_25d.py` |
| What a harness is and can do | `workers` | `workers.facts`, `workers.adapter` | `tests/test_worker_adapters.py` |
| Can a harness keep a restriction | `restrictions` | `restrictions.refusal` | `tests/test_delegation.py` |
| Life of a job | `runner`; its words: `job_states` | `runner.start`, `runner.cancel`, `job_states.canonical` | `tests/test_runner.py`, `tests/test_job_states.py` |
| How often to correct | `correction` | `correction.RetryBudget` | `tests/test_correction.py`, `tests/test_retry_25d.py` |
| Did a check pass | `verify_loop`; a task's evidence: `verification` | `verify_loop.run_profile`, `verification.verify_task_obj` | `tests/test_verify_loop.py`, `tests/test_verification.py` |
| Whose work it is | `contribution`; the file: `contribution_ledger` | `contribution.summarize`, `contribution_ledger.append_event` | `tests/test_contribution.py`, `tests/test_contribution_binding_25d.py` |
| Who owns a project's plan | `continuity_lease` | `continuity_lease.require_lease_auth` | `tests/test_continuity.py`, `tests/test_continuity_25b.py` |
| What an error looks like to a person | `errors` | `errors.AtlasError`, `errors.fail`, `errors.operation` | `tests/test_cli_files.py`, `tests/test_optional_parts.py` |
| What is a secret, and what names a person | `redact` | `redact.redact`, `redact.holds_credential`, `redact.impersonal` | `tests/test_security_25c2.py`, `tests/test_job_states.py` |
| Where files are; what a path really is | `paths` | `paths.AtlasPaths`, `paths.canonical`, `paths.is_within` | `tests/test_home.py`, `tests/test_security_boundaries.py` |
| Writing a file whole or not at all | `fsutil` | `fsutil.atomic_write`, `fsutil.write_json` | `tests/test_core.py` |
| Locks | `platforms` for the system call, `fsutil` for a lock file, `coordination` for shared resources | `platforms.locked`, `fsutil.file_lock`, `coordination.acquire` | `tests/test_coordination.py` |
| Which processes are ours, and ending them | `owned` | `owned.keep`, `owned.kill_group`, `owned.same_process` | `tests/test_owned_processes.py` |
| Which system this is, and what it can do | `platforms` | `platforms.sandbox_refusal`, `platforms.memory` | `tests/test_platforms_25d.py` |
| What a sandbox on Linux or Windows must keep | `fence`; how: `bubble` (Linux), `cage` (Windows) | `fence.Fence`, `bubble.command`, `winfence.prepare`, `cage`, `winjob` | `tests/test_bubble.py`, `tests/test_cage.py` |
| Which sandbox tests must have run | `dev/sandbox_gate.py` | the list `dev/sandbox-tests.toml` | `tests/test_sandbox_gate.py` |
| What a worker's copy may change in the project | `staging` | `staging.make`, `staging.apply` | `tests/test_staging.py` |
| Installing and removing the program | `scripts/install.py`; the launchers only find a Python | | `tests/test_installer.py`, the workflow `tests` |
| Release discovery, trust checks, self-upgrade and auto-update policy | `upgrade_versions`, `upgrade_trust`, `upgrade_plan`, `upgrade` | `upgrade.check_for_updates`, `upgrade.perform_upgrade`, `upgrade.auto_status` | `tests/test_upgrade_versions.py`, `tests/test_upgrade_trust.py`, `tests/test_upgrade.py`, `tests/test_upgrade_cli.py` |
| Does an installation work | `selfcheck` | `selfcheck.run` | `tests/test_setup.py` |
| Is a shared resource free | `coordination`; for schedules `sched.resources` | `coordination.status` | `tests/test_coordination.py`, `tests/test_sched_resources.py` |

## Alike on purpose

These look like duplicates and are not. Do not merge them.

- `manual/verify.py` replaces private names by itself. It must also work where Atlas cannot be installed, so it cannot call `redact.impersonal`.
- `tests/portable` and `selfcheck` try some of the same things. The first is for developers and goes deeper; the second ships with Atlas and speaks to its user.
- `job_states` has three vocabularies. The job record, the scheduler's database and the ledger are formats on disk with different words. It translates; nobody else does.
- `owned.kill_group` ends one group and knows its leader. `owned.end_group` runs in the guardian that must also find processes that left the group.
- `redact.redact` masks text for people. `redact.holds_credential` refuses to store. A refusal must be stricter than a mask.
- `worker_policy` limits a session, `policy` limits a home. Both must agree; neither replaces the other.
- `compact.escalation_advice` advises the lead after one run. `verify_loop.run_loop` repeats runs within a budget.
- Validation of schedules, agents and projects repeats some shapes. Each has its own schema and its own approvals.
