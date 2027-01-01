# Providers

A provider is a way to start a worker. You need one only for `atlas run`, `--verify` repairs and scheduled agent steps. Loading agents, sharing skills and MCP work without any, and so does `atlas verify`, where a trial on this computer shows that the sandbox closes.

## Which case is yours

| You have | You can | Not possible |
|---|---|---|
| **No model, no subscription** | try everything in the [tutorial](quickstart.md): agents, skills, projects, approvals, schedules, `atlas review`; sandboxed checks where a trial on this computer shows that the sandbox closes | have an agent do something |
| **Only an AI coding tool** with its subscription | connect it and load agents into its sessions. It works with its own model, as before. Set up nothing on this page | |
| **Only a local model** | authorize it as `pi-local` below and use `atlas run`; on Linux and Windows only where a trial on this computer shows that the sandbox closes | a cloud worker: macOS, and Codex on Linux |
| **Both** | work in your coding tool, and hand suitable tasks to the local model where the sandbox closes | Atlas does not choose between them by itself |

Atlas does not need a particular model or computer. It downloads none, starts no model server for you unless you describe one, and never uses a paid provider that you did not authorize. How large a model your computer can run is up to that model's server.

**The rest of this page is about workers.** Claude and Antigravity as workers are macOS only. Codex also works on Linux, always inside the project; no task with an account has been tried there. On Windows it is refused. On Linux and Windows Atlas starts a local worker with Pi and a model server on 127.0.0.1, and runs sandboxed checks, only when a trial on this computer shows that the sandbox closes: [platforms.md](platforms.md).

| Id | Starts | Where the model runs | Isolation |
|---|---|---|---|
| `claude` | Claude Code (`claude -p`) | cloud | the tool's own permission settings |
| `codex` | Codex CLI (`codex exec`) | cloud | the tool's own sandbox |
| `antigravity` | Antigravity CLI (`agy`) | cloud | the tool's own permission settings |
| `pi-local` | Pi with your model server | this computer | the sandbox of this system, set up by Atlas |

These four are the only kinds that can start workers; you can add more local servers. "Compatible" is explained in [compatibility.md](compatibility.md). Atlas signs in to nothing: the cloud tools use the login you already have, and a run counts toward that account. `atlas models` shows each provider's state.

## Authorize a provider

All are off. In `~/.atlas/config/providers.yaml`:

```yaml
schema_version: 1
providers:
  codex:
    delegation_authorized: true
```

```sh
atlas run code-reviewer --provider codex --cwd ~/code/website --task "List the risky parts of this module"
```

Before you authorize a cloud provider, know that:

- the task text, and any file the worker reads, goes to that company;
- Codex's read-only sandbox stops writes, but does **not** stop it reading files outside the project;
- Claude and Codex workers get none of the MCP servers, plugins or connectors that you set up in those tools. For Codex (0.169.0 or later, see [compatibility.md](compatibility.md#codex-versions)), Atlas asks it before each run and refuses the run if one is left. An Antigravity worker may load them;
- `claude` and `antigravity` have no sandbox that Atlas can rely on, so runs are refused. You can accept that with `allow_unsandboxed_cloud_runs: true` in `config/policy.yaml` and `atlas policy approve`. Loading agents into a session is not affected.

To choose a cloud model with `--model`, list it first under `models:` of that provider, as `- id: <name>`. Without `--model`, the tool uses its own setting.

## Local models

You need the Pi command-line tool and a server on this computer with an OpenAI-compatible API, such as llama.cpp's `llama-server`. Atlas does not install, start or download either.

```yaml
schema_version: 1
providers:
  pi-local:
    endpoint: http://127.0.0.1:8080/v1
    delegation_authorized: true
    models:
      - id: my-model               # the name your server uses
        context_window: 32768
        max_output_tokens: 8192
        capabilities: [tool_calling]
```

```sh
atlas doctor --system
atlas run code-reviewer --provider pi-local --model my-model --cwd ~/code/website --task "Explain this project"
```

A local run without an agent works too, but it cannot read any project file: file access comes from the agent's permissions.

- The address must be on this machine. Anything else is refused.
- A model is always required, unless the provider has a `default_model` or the agent names one.
- `health_path` is where the server answers `200` without a key. The default is `/health`.

  | Server | usual `endpoint` | `health_path` |
  |---|---|---|
  | llama.cpp `llama-server` | `http://127.0.0.1:8080/v1` | leave it out |
  | Ollama | `http://127.0.0.1:11434/v1` | `/api/version` |
  | LM Studio | `http://127.0.0.1:1234/v1` | `/v1/models` |
  | another OpenAI-compatible server | its address, ending in `/v1` | `/v1/models` |

  Addresses are from each program's documentation; check yours. Use the model name that the server itself lists. Some of these servers can also pass requests on to a cloud model: then Atlas cannot see that the text leaves your computer, so do not enter such a model as local.
- For a server that needs a key, use a reference: `api_key_ref: "keychain:my-server"`, `"file:~/keys/my-server"` or `"env:MY_KEY"`. Never write the key itself.
- `max_concurrent_runs` is 1 for a local provider by default. The policy's `max_concurrency` (2) and the agent's own `execution.max_concurrency` (1 in the examples) also apply; the smallest counts.

### Several servers

Add a provider of your own with the same executor:

```yaml
  second-server:
    harness: pi
    executor: pi
    locality: local
    auth: local
    isolation: kernel_sandbox
    endpoint: http://127.0.0.1:8081/v1
    delegation_authorized: true
    models: [{id: other-model}]
```

### One large model at a time

If two models do not fit in memory, one can stay loaded and another be loaded only for a run:

```yaml
  pi-local:
    endpoint: http://127.0.0.1:8080/v1
    delegation_authorized: true
    default_model: main-model
    model_switch_control: /usr/local/bin/model-server     # your script; called with `stop` or `start`
    model_processes: [my-server]                          # other server programs to wait for
    models:
      - id: main-model
      - id: big-model
        on_demand:
          endpoint: http://127.0.0.1:8081/v1
          argv: [/opt/homebrew/bin/llama-server, --model, /models/big.gguf, --port, "8081"]
          files: [/models/big.gguf]
          minimum_free_percent: 60
          startup_seconds: 300
```

An on-demand model must be asked for by name. Atlas stops the main server, waits until known model servers have exited and memory is free, runs the job, and starts the main server again, also after a failure or when the program that asked for the job is stopped. If that fails, it leaves a hold that keeps other runs away: see `atlas resources status` and the job's `model-switch.log`, whose last line starting with `atlas:` says whether the main server was restored. If the switching process itself was killed, for example by a power cut, the next run that may wait at least 60 seconds finishes the switch: it first proves that no process owns it any more, then makes sure the main server runs, then lifts the hold. A run that cannot wait only lifts it if the main server already answers. After a restoration that failed, repair the cause and run `atlas resources recover <resource>`. If the on-demand server outlived the process that guarded it, that server is ended first, recognised by its process number and start time; no other program is touched. A hold is never lifted because of its age.

Before the switch, Atlas waits until no program is connected to the main server (`drain_seconds`, default 60) and gives up rather than cut off somebody's answer. This feature stops and starts your model server, so try your script by hand first.

## If something is unavailable

Atlas never silently switches providers or models. What happens depends on how the work was started:

| You | Atlas |
|---|---|
| name a provider or model (`--provider`, `--model`) | uses exactly that, or refuses |
| name none | uses the provider of the harness you call from (`inherit`), or the one the agent or worker policy fixes. If that is unavailable, it refuses |
| set `--on-unavailable ask_leader` or `direct_leader` | starts nothing else; it tells your session to ask you, or to do the work itself |
| start a schedule with one route | waits or fails, as the schedule says |
| start a schedule with several routes | tries the routes you listed, in your order, under the conditions you approved. It records which one was used. See [scheduling.md](scheduling.md#which-harness-and-model) |

No setting allows Atlas to pick a provider, model or account that you did not list.
