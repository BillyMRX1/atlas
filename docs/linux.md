# Atlas on Linux

For x86-64 and ARM64. Atlas confines a local worker and runs project checks there with bubblewrap. This page says what to install, what is protected, and what is still refused. Windows: [windows.md](windows.md). Every system: [platforms.md](platforms.md).

## 1. What you need

- Linux on x86-64 or ARM64.
- Python 3.12 or later, or [uv](https://docs.astral.sh/uv/), which brings Python if you have none.
- bubblewrap 0.8 or later.
- No administrator rights, and no service of your own.

Install bubblewrap with your distribution:

```sh
sudo apt install bubblewrap        # Debian and Ubuntu
```

```sh
sudo dnf install bubblewrap        # Fedora
```

```sh
sudo pacman -S bubblewrap          # Arch
```

Pi's `grep` and `find` need `rg` (ripgrep) and `fd` (on some systems `fd-find`). They are optional. Atlas takes them from your Pi folder (`.pi/agent/bin`) or from `PATH` and copies them into the folder of the run; without them the worker works without them.

Then install Atlas as [installation.md](installation.md) says, and ask what this computer can do:

```sh
atlas doctor --system
```

The answer names bubblewrap, its version, and the result of a short trial on this very computer. Only a trial that closes the sandbox lets a worker start.

## 2. If the doctor says that user namespaces are not allowed

Some distributions allow user namespaces only for programs they know. A bubblewrap that you built yourself may then be refused, while the one from your distribution works, because the bubblewrap package of the distribution usually brings its own permission. Use that package. If there is no package for your system, ask your administrator to allow user namespaces for your account. Or go on without workers: the rest of Atlas works, and you can still load every agent into your own tool.

Atlas never asks you to switch a protection off, and you should not do it either. A refusal stays a refusal.

## 3. What runs, and what is refused

It runs:

- local workers with Pi and a model server on 127.0.0.1 (`atlas run`)
- Codex as a worker, always with its limits to the project, also when the agent does not ask for them. Before every run Codex must prove that its own sandbox starts a command, and refuses to read or change a file outside and to list `/tmp` and `/var/tmp`. Tried with Codex 0.180.0 without an account: its sandbox on real Linux machines, not a whole task. It needs user namespaces, as bubblewrap does. A writing Codex works in the project itself, not on a copy. In the project folder it cannot write `.git` and the other names that Atlas [never brings back](#5-how-changes-come-back); in subfolders it can make new ones, so look at what it added before you start a tool there.
- project checks (`atlas verify`) and the checks after a run (`atlas run --verify`)

It refuses:

- Claude and other cloud tools as workers. What holds Claude there is only its own rules for tools, not a sandbox of the system, and it could not be tried without an account.
- checks that must listen on a port that other programs reach, and checks that need the internet. A profile that asks for local network, for example `flutter` or `gradle`, is therefore refused on Linux.
- anything that needs a window, a screen or a graphics card.
- `atlas qa` for a desktop build, which would run with your own rights. An Android app in an emulator works on every system, because Atlas only speaks to it through `adb`; iOS needs a Mac.

## 4. How it is protected

Each worker and each check runs in its own namespaces: its own user, its own process numbers, its own network, its own IPC and its own hostname. Every capability is dropped, and the run dies with Atlas.

Only the project and Atlas's job folder are there. The rest of the system is read-only, and a few system files are shown. Your home is not there, apart from the way to a toolchain that the profile names.

There is no network but one relay: a small forwarder outside the sandbox reaches the model's port on 127.0.0.1 and nothing else. A check has no network at all.

Checks also use Landlock, a kernel filter that limits which programs a process may start. When a check profile says `project_executables: false`, a check can start programs only from the system folders, its toolchains and its own temporary folder. Workers do not use it; for them the namespaces and the mounts do that work.

When the run ends, the namespaces are gone, and every process inside them is ended with them.

## 5. How changes come back

The Linux kernel cannot refuse a name that does not exist yet, as macOS does. So a worker that may write does not write in the project. It works on a copy. After every process of the worker has ended, Atlas looks at each change and brings the allowed ones into the project.

Never brought back:

- `.git`, and the folders of editors and AI tools: `.claude`, `.codex`, `.cursor`, `.gemini`, `.pi`, `.vscode`, `.plastic`, `.husky`, `.agents`, `.opencode`, and the files `.gitmodules`, `.mcp.json` and `.envrc`
- folders that the project closed, and folders that the project made read-only
- links that lead out of the project, and links with an absolute target

If a file changed in the project while the worker ran, the project keeps its version and the job ends with `workspace_conflict`. The job then names the folder that holds the worker's version. A worker that you stopped, or that failed, changes nothing: its copy stays where the job says.

A project over 200,000 files or 4 GB is refused before anything is copied.

## 6. What has not been tried

WSL counts as Linux for Atlas, and nobody has tried Atlas under WSL. On GitHub's own x86-64 machine with Ubuntu, a clean virtual machine, the sandbox tests run on every push. There these passed: the files and the network of the sandbox, a worker that reads and writes, cancelling, a correction round after a failed check, a worker started by a schedule and cancelled there, and the real Pi 1.12.0 against a stand-in model server. Before that, a real local model ran with the real Pi on Ubuntu 26.04 in an emulated x86-64 machine. ARM64 was tried in a container on a developer's computer, not on a machine of its own.

Not tried: an ordinary Linux desktop computer, other distributions, and WSL. If you try Atlas on one, please [say what you found](https://github.com/BillyMRX1/atlas/issues/new?template=8-evaluation.yml).

More: the [security model](security-model.md) and [troubleshooting.md](troubleshooting.md).
