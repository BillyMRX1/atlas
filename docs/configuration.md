# Configuration

Your settings are plain files in the Atlas home. A new home has most of them, with nothing switched on. Create `commands.yaml` and `scheduler.yaml` when you need them.

| File | Holds | Change it by |
|---|---|---|
| `config/providers.yaml` | providers you authorize, your model server and models | editing |
| `config/projects.yaml` | folders workers may use | `atlas projects set` |
| `config/policy.yaml` | your limits | editing, then `atlas policy approve` for looser values |
| `config/verify_profiles.yaml` | your checks | editing |
| `config/commands.yaml`, `config/commands.d/*.yaml` | commands that schedules may run | editing |
| `config/scheduler.yaml` | scheduler settings (optional) | editing |
| `mcp/registry.yaml` | MCP servers | `atlas mcp add` |
| `agents/`, `skills/global/` | your agents and skills | `atlas agents`, `atlas skills` |

Shipped facts and limits are in the program's `defaults/` folder. Your files add to them. `atlas doctor --system` reports a file it cannot read. Complete samples: [`examples/`](../examples/). A guided tour: [customization.md](customization.md).

## Projects

A folder that is not registered cannot be used. Access is `never`, `read_only` or `write`. In the file, a path must be absolute or begin with `~/`.

```sh
atlas projects set website --path ~/code/website --access read_only --reason "reviews only"
atlas projects set website --access write --reason "allow edits"
atlas projects set website --worker pi-local:my-model --reason "only my local model"
atlas projects list
atlas projects history website
atlas projects remove website --reason "finished"
```

A registered folder inside another one has its own access, which can be stricter or, if you approve it, wider than the outer one. Worker policies and agent lists of all enclosing projects always apply. A run or check started in the outer folder cannot get around the rules of an inner one: a run is refused, and a check cannot read it. `--agent <slug>` (repeatable) limits which agents may work there, and replaces the earlier list. To take a worker or agent limit off again, remove the project and register it anew. Once the first project is approved this way, access that someone widens by editing the file directly is refused. If you wrote projects into the file by hand first, approve it as it is with `atlas projects baseline`; until then the file itself counts.

## Limits

`atlas policy show` prints the limits in force. A stricter value in your `config/policy.yaml` applies at once. A looser one is ignored until you run `atlas policy approve`, which approves exactly that version of the file. `protected_paths` can only grow.

| Limit | Shipped value | Highest value you can approve |
|---|---|---|
| `default_tool_access` | `deny` | |
| `max_timeout_seconds` | 1800 | 3600 |
| `max_delegation_depth` | 1 (a worker cannot start workers) | 3 |
| `max_concurrency` | 2 (an agent's own `execution.max_concurrency` can be lower) | 8 |
| `allow_unsandboxed_cloud_runs` | `false` | `true` |
| `approval_expiry_minutes` | 60 | 1440 |
| `delivery.max_bytes`: skills and references in a worker's prompt | 60000 | 400000 |
| `delivery.private_to_providers`: cloud providers that may receive an agent's own skills and references | none | any you authorized |
| `delivery.shared_skills`: which content of shared skills workers get | `approved` | `live` |

These protect your machine. There is no limit on the number of agents, skills, models, projects or schedules.

## Who does the work

A worker policy limits which provider and model a run may use.

| Mode | Effect |
|---|---|
| `inherit` | the calling harness's own provider and model (default) |
| `local_only` | only providers on this machine |
| `fixed_worker` | exactly one provider and model |
| `approved_pool` | any from a list |
| `direct_only` | no workers; do the work in the session |

```sh
atlas --caller claude worker-policy set local_only
atlas --caller claude worker-policy show
atlas --caller claude worker-policy clear
```

A session policy belongs to one caller and stays until it is cleared, also after that session ends. It is a default, not a guard: the connected tool can change it, or name another worker for one task. A project's policy (`atlas projects set … --worker` or `--local-only`) is a hard limit that nothing in a session can widen. `--on-unavailable` says what happens when the worker is not available: `refuse` (default), `ask_leader` or `direct_leader`. None of them picks another provider.

Check a decision without starting anything: `atlas resolve --agent code-reviewer --cwd ~/code/website`.

## Shared resources

Several Atlas homes on one Mac share model servers, the GPU and build capacity through locks. To keep Atlas away for a while:

```sh
atlas resources status
atlas resources hold gpu --reason "benchmark" --hours 2
atlas resources release gpu
```

These locks are a courtesy between Atlas homes. Other programs do not see them, unless you start them with `atlas resources run <resource> -- <command>`.

### Waiting for a busy local model

A run whose local model is in use is refused with `concurrency_limit`, unless it may wait: with `atlas run … --queue 300`, or for every run through `config/policy.yaml`:

```yaml
queue:
  default: {wait_seconds: 300, priority: normal}
  callers:                       # the --caller label
    my-chat: {wait_seconds: 30, priority: interactive}
    nightly: {wait_seconds: 1800, priority: background}
```

- Order: `interactive`, `scheduled`, `normal`, `background`. Each step is worth two minutes of waiting, so an urgent request overtakes but nobody waits forever. Running work is never stopped.
- A program that is killed while it waits leaves the queue at once. A person's reservation is not waited for: such a run is refused with `resource_held`. A run inside a run does not wait either, because the outer run may hold the very slot.
- The time limit of a run starts when its turn comes. The connected tool `atlas_run_agent` waits at most 45 seconds.
- Scheduled agent steps wait by themselves, up to 10 minutes at a time, with priority `scheduled`.

`atlas resources status` shows for each local model server: `ready`, `busy`, `switching`, `loading`, `on_demand` (another model runs), `reserved` (by a person), `offline`, `failed` (not restored after a switch) or `stale` (a switch was cut off), and who waits.

## Backups

Each applied change keeps a copy of what it replaced.

```sh
atlas backups
atlas rollback <backup-id> --apply
atlas changes recover               # after an interrupted change
```

A file that you changed since is reported as a conflict and left alone.
