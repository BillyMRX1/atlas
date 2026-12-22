# Troubleshooting

Start with `atlas doctor`. `atlas resolve` says in `delegation` whether this provider and model may do delegated work, and if not, every reason. The project's own permissions are checked when a run starts. For the scheduler, use `atlas scheduler doctor`. Errors end with a code in brackets.

| Code or symptom | Meaning | What to do |
|---|---|---|
| `atlas: command not found` | not on your `PATH` | `uv tool update-shell`, then a new terminal |
| `not_initialized` | no home yet | `atlas init` |
| `not_empty` | `init` found files in the folder | set `ATLAS_HOME` to an empty folder |
| `home_too_new` | the home was made by a newer Atlas | install that version |
| `approval_required` | only you can approve this | run the command, or `atlas changes apply <id>`, yourself in a terminal |
| `caller_unknown` | Atlas does not know which provider to use | add `--provider` |
| `delegation_unauthorized` | the provider is off | [providers.md](providers.md#authorize-a-provider) |
| `isolation_unavailable` | the provider has no sandbox that Atlas accepts, or, for Codex, its version is older than 0.169.0 or cannot be read, or its MCP servers cannot be listed or switched off; the message says which | use `load`, another provider, update Codex, or read [providers.md](providers.md#authorize-a-provider) |
| `provider_unavailable` | program missing or not answering, or model server not answering | `atlas doctor --system`; for a server, check `health_path` |
| `model_required` | a local provider needs a model | add `--model`, or set `default_model` |
| `workspace_unauthorized` | the folder is not registered, or holds a stricter project | `atlas projects list`, `atlas projects set` |
| `worker_policy_denied` | a session or project policy forbids this worker | `atlas worker-policy show`, `atlas projects list` |
| `agent_scope_denied` | this agent may not work in this project | `atlas projects set <id> --agent <slug> --reason …`. This replaces the list, so name every agent that may work there. Or change `scope` in the agent's profile |
| `resource_held`, `resource_busy`, `concurrency_limit` | something else is using it | `atlas resources status`; try later |
| `not_a_release` | a source checkout cannot be connected to a harness | install Atlas: [installation.md](installation.md) |
| an agent is `modified` | its files were edited directly | `atlas agents create <slug> --from-agent <slug>`, then `apply` |
| `atlas run` succeeded but the answer is wrong | success means that the worker finished | give a clearer task, or add `--verify` |

## A check is `blocked`

- **"not an executable this sandbox allows"**: the program is in a place the sandbox does not trust. The `python` sandbox accepts Python from uv (`~/.local/share/uv/python`), Homebrew and Apple's command line tools. pyenv, conda and python.org builds are not accepted yet.
- **missing capabilities**: ask yourself for a grant with `atlas verify <profile> --request-grant`.
- **`make`, `git` or a compiler is refused**: those need Apple's command line tools folder. Add them under `extend:` like `cargo-test` in [`examples/verify_profiles.yaml`](../examples/verify_profiles.yaml).
- **no `sandbox:`**: the profile must name one. See [security-model.md](security-model.md#verification-sandboxes).

## The harness does not see Atlas

Start a new session. Run `atlas doctor`: `drift` means that someone changed the entry, `conflict` means that another entry has the same name. Atlas leaves both alone and says how to fix them.

## Reporting a bug

Include `atlas version`, `sw_vers` and `atlas doctor`. The last one prints paths with your user name: remove what you do not want to share. Never post files from `~/.atlas/state` or `~/.atlas/logs`.
