# Security model

## What Atlas protects

Atlas assumes that you are honest and that models, project files, web pages and tool output may not be. It aims to make sure that a worker cannot use more than you gave it, and that nothing but you can give more.

| Rule | How it is kept |
|---|---|
| Deny by default | no provider, project, MCP tool or schedule is allowed until you allow it |
| Only you widen access | approval needs a code typed in an interactive terminal, or the local web page, which starts only from one. Atlas workers and MCP callers cannot give it. Its limits are [below](#what-an-approval-protects). |
| You approve what you saw | an approval covers the exact files and content that were shown, and expires |
| Edits to the project list do not count (see [which edits count](#which-edits-count)) | from the first `atlas projects set` on (or `atlas projects baseline`), access added by editing `projects.yaml` is refused. A list written by hand before that is trusted as written. |
| Registered folders only | the folder is resolved through links. The innermost registered project decides the access; worker policies and agent lists of all enclosing projects apply too. Work in an outer folder is refused if it would break the rules of an inner one. |
| Sandboxed local workers | the kernel of the system limits files and allows only the model server on the network |
| Checks are sandboxed too | code that a worker may have changed runs with no network and a limited view of the disk |
| No weaker second choice | if the sandbox cannot be used, the run is refused |
| No silent switch | a direct run uses one provider and model, or stops. A schedule uses only the routes you listed and approved. The model that answered is recorded where the tool reports it; [schedules](scheduling.md#which-harness-and-model) and on-demand models check it |
| Secrets stay out | settings hold references. Values go only to the process that needs them and are masked in stored output. |

## Linux

Local workers and checks use [bubblewrap](linux.md) there instead of `sandbox-exec`. Two differences to macOS matter:

- macOS refuses names by pattern in the kernel, so `.git` and the folders of AI tools can never be written. Linux mounts cannot refuse a name that does not exist yet. A writing worker therefore works on a copy, and Atlas brings the changes back afterwards through a filter that refuses the same names. A file that changed in the project meanwhile stays as the project has it, and the job says `workspace_conflict`.
- bubblewrap keeps files, processes and the network. It does not filter system calls. Landlock limits which programs a process may start, and checks use it: when a profile says `project_executables: false`, a check can start programs only from the system folders, its toolchains and its own temporary folder. Workers do not use it.

What you install, what runs and what is refused: [linux.md](linux.md).

## Windows

Local workers and checks use AppContainer, which belongs to Windows itself, with a job object to end the run. You need no administrator rights, no service and nothing to install, and only Pi works there as a worker.

- Of your files the program sees one folder of its own. It can also read what Windows shows to every app: Windows' own files, some installed programs, and parts of the registry, also of your account. Atlas does not close the registry. Atlas copies the project into it, also for a worker that only reads, and copies Pi and the tools a check needs. Atlas gives rights only inside that folder and never changes the rights of the user's folders.
- There is no network but the port of the model. A check has no network at all.
- When the run ends, is cancelled, or the Atlas process that watches it ends, Windows ends every process of it.
- Atlas tries the sandbox once per program start with a harmless command. Only when it can write in its own folder, and cannot read or write a closed folder, list the user folder, or reach a port of 127.0.0.1, does it say verified. Otherwise Atlas refuses workers and checks, and says why. No setting changes that.
- Over SSH, and in a service, the session has no desktop of a person. There Atlas gives the container of the run a few rights to that invisible session, and takes them back at the end: to start and to make windows, but not the clipboard, the screen, or the keys of others. In an ordinary desktop session nothing changes. If the trial still fails, Atlas refuses as before.
- Changes come back as on Linux. Refused as well on Windows: links, and names that Windows opens as another file, such as `VENDOR~1` or `con.txt`, or a name that ends with a dot or a space. Letter case does not count for closed folders.

The evidence is GitHub's Windows Server 2025 machine and one Windows 11 computer (x86-64, Home, a preview build), with the rights of an ordinary user, over SSH and in its owner's desktop session, where the tests ran by themselves; no person has worked with it there yet. What runs, what is refused and how to try it: [windows.md](windows.md).

## What an approval protects

Some changes give more access or remove something: registering a folder, letting an agent write, adding an MCP server, loosening a limit, connecting a tool, activating a schedule. Atlas stages them, shows them, and applies them only after you confirm, usually with a short code.

Changes that widen nothing, such as a new read-only agent, a new skill or a schedule that is not activated, ask `y/N` in a terminal. A connected tool or a script can apply them without asking you. They are recorded and backed up like the others.

- **Atlas controls** its own front doors. A worker, an MCP call, or a command without an interactive terminal can stage such a change and is refused when it tries to approve it.
- **Atlas cannot tell** you from another program that runs under your macOS account and imitates a terminal, or that edits Atlas's own files. The approval is a safeguard against mistakes and overreach, not a lock against software you already trust with your account.
- **Your part:** if you let a coding tool run any shell command without asking, or control your terminal or screen, you give it what you can do, including this. Let it ask before commands that contain `atlas changes apply`, and read the plan before typing the code.

## Which edits count

Settings are files, and most count as soon as you save them. That includes authorizing a provider in `providers.yaml`, a server in `mcp/registry.yaml`, a check and a command. Atlas ignores or refuses unapproved edits only for wider project access, looser policy limits, changed agents and changed schedules. So do not let a tool write in your Atlas home, and look at the files if one did.

## What Atlas does not protect

- **Your own account.** Other programs running as you can change the Atlas home and the Atlas program, or imitate a terminal. That includes a coding tool that you let run any shell command.
- **Cloud workers' reading.** On macOS, Codex's usual sandbox restricts writing, not reading: a Codex worker can read any file that you can, unless its agent [requires](compatibility.md#limits-of-each-worker) `read_project_only`. On Linux every Codex worker is held inside the project. The Claude and Antigravity workers have no sandbox that Atlas relies on, and are refused unless you accept that.
- **Skills and references in prompts.** `atlas run` sends the text of an agent's shared skills to the provider you chose. The agent's own skills and references go to a cloud provider only if you approved that. Values that look like secrets are masked, but do not rely on that: keep secrets out of skills. A replaced shared skill reaches workers only after you [approve its new content](agents.md#approved-skill-content), but at once every tool that `atlas sync` connected it to.
- **Instruction files.** A worker that may write in a project can change its `AGENTS.md` or `CLAUDE.md`, which your tools read later. Review them like code. Tool settings folders are closed to local workers; see [below](#folders-that-local-workers-can-never-write).
- **Loaded agents.** With `load`, the limits are those of your coding tool.
- **MCP servers.** They are programs running as you.
- **Native subagents** that a coding tool starts by itself.
- **Masking** finds common secret formats. It is a safety net; do not rely on it.
- **`sandbox-exec`** is marked deprecated by Apple, though it works in current macOS versions. If it is removed, Atlas refuses to run local workers.

## Protected places

Atlas closes these places to **local workers and checks**, also when they lie inside a registered project: `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, cloud and container credentials, keychains, and the login files of Claude Code, Codex and Pi. A local worker cannot write a project's `.git` folder either.

Atlas refuses to start **any** worker in a folder that is, or contains, one of these places. It cannot stop a **cloud worker** from reading them elsewhere on your Mac.

Add your own with `protected_paths` in `config/policy.yaml`.

## Folders that local workers can never write

In a project with write access, a local worker still cannot write these names, at any depth and in any letter case:

- folders: `.git`, `.plastic`, `.husky`, `.claude`, `.codex`, `.gemini`, `.cursor`, `.pi`, `.agents`, `.opencode`, `.vscode`
- files: `.gitmodules`, `.mcp.json`, `.envrc`

You may rely on this list: names can be added, and none will be removed without a note in the changelog. So a project can keep a program that checks a worker's result in such a folder, for example `.claude/checks/`, and the worker cannot change it. This does not hold for cloud workers; limit the project to local ones with its worker policy. A registered command writes there only if its `project_writes` names the folder.

## Projects inside projects

A folder may be registered inside another one with stricter rules. Then the strictest rule that applies to the run counts:

| Run in the outer folder | Inner project is `never`, or excludes this agent or worker | Inner project is `read_only` |
|---|---|---|
| Worker, local or cloud | refused | refused if it may write |
| Check or registered command | runs; the inner folder is closed (also if it has any agent or worker rule) | runs; the inner folder cannot be written |

A worker is refused rather than started with a gap it does not know about. For local workers the kernel closes the inner folders as well, as a second layer. An inner project may have *wider* access than the outer one only if you approved exactly that; the approval names both.

## When a run ends

When Atlas reports a run as finished, nothing the run started should still be changing files. For local workers, checks and registered commands Atlas enforces this; for cloud workers it is a best effort. The table says why. Both apply to a normal end, a failure, a time limit, a cancellation, and when the process that watches the run is killed.

| Started by | How Atlas recognises it | Guarantee |
|---|---|---|
| Local workers, checks, registered commands | a random mark in the kernel sandbox. Every child inherits it and none can remove it | enforced: all are ended before the project is free again. If Atlas cannot confirm it, the job fails with `cleanup_failed` |
| Cloud workers (Codex, Claude, Antigravity) | their children, by parent and process group, while the run lasts | best effort: a program that detaches twice within milliseconds is missed |

- **Never ended:** your own programs, model servers, the scheduler, other runs. None of them carries the mark. A background service that a cloud harness shares between its sessions is left running, and the job says so.
- **The keeper.** Beside each run Atlas starts a small process that ends the run if its watcher dies. If both are killed at once, for example by `kill -9`, the run is ended when somebody next asks for the job, such as with `atlas jobs`; until then the project stays locked.
- **To keep something running** after a job, start it yourself or give it to launchd. A run cannot leave a service behind.
- **Limits of macOS:** a process is ended by its number, checked immediately before; macOS offers no way to make both one step. A restart of the Mac ends everything anyway.

## Verification sandboxes

Each profile in `verify_profiles.yaml` names a sandbox. Without one it is blocked.

| Sandbox | Extra access that you must grant |
|---|---|
| `generic`, `python`, `node`, `web`, `dart` | none |
| `flutter` | local network |
| `gradle` | shared Gradle cache (reading), local network |
| `unity` | licensing service, some shared folders, local network |

```sh
atlas verify <profile> --request-grant --cwd <project>
atlas verify <profile> --revoke-grant --cwd <project>
```

For another language, name its program and folder under `extend:` in your profile (see `cargo-test` in [`examples/verify_profiles.yaml`](../examples/verify_profiles.yaml)); that needs a grant too.

A grant belongs to one project and to the exact commands and access. Change either and you must grant again.

## The local web page

`atlas gui` listens only on `127.0.0.1`. The address it prints contains a one-time code that works for ten minutes. Requests are checked for host, origin and a session token. Do not share the address or expose the port.

## Network and telemetry

Atlas sends no telemetry. Under default settings, Atlas makes no unsolicited update checks and connects only to the local model servers and MCP servers that you configure. On development builds after `v0.5.0-alpha.3`, `atlas upgrade --check` (or an explicitly owner-enabled `atlas upgrade auto` timer) contacts only the public GitHub Releases API (`https://api.github.com/repos/BillyMRX1/atlas/releases`) without authentication and never reads `GITHUB_TOKEN`, `GH_TOKEN`, or harness credentials. Automatic upgrades are disabled by default, delegated workers cannot enable or run upgrades, and unattended activation fails closed until releases carry verified cryptographic publisher authenticity ([decision 0017](decisions/0017-self-upgrade-and-automatic-updates.md)). The tools Atlas starts for you make their own connections.

To report a problem, see [SECURITY.md](../SECURITY.md).
