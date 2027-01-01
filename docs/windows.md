# Atlas on Windows

For Windows 10 and 11 with PowerShell. You need no administrator rights and no WSL. WSL counts as Linux: [platforms.md](platforms.md).

**What you get:** agents, skills, project permissions, approvals, the MCP server for your AI tools, handoffs, code review without a model, the web page, and schedules while you keep the scheduler open. **Workers and checks:** `atlas run` with Pi and a model server on 127.0.0.1, and `atlas verify`. How they are held, and where that was seen, stands [below](#workers-and-checks). Codex, Claude and Antigravity as workers stay refused. You can still load every agent into your own AI tool.

## 1. What you need

One of these:

- [uv](https://docs.astral.sh/uv/getting-started/installation/), for example with `winget install --id=astral-sh.uv -e`. It brings Python if you have none.
- [Python](https://www.python.org/downloads/) 3.12, 3.13 or 3.14, 64 bit.

[Git](https://git-scm.com/download/win) is useful, not required.

## 2. Install

```powershell
git clone --branch v0.5.0-alpha.1 https://github.com/BillyMRX1/atlas.git
cd atlas
.\install.cmd
```

It shows its plan and asks. To only look, use `.\install.cmd --plan`.

**Without Git:** open the [release page](https://github.com/BillyMRX1/atlas/releases/tag/v0.5.0-alpha.1), download *Source code (zip)*, unpack it, open that folder in the terminal, and run `.\install.cmd`. Windows may ask whether you want to run a downloaded file. It is short: open it in Notepad first.

There is no `.ps1` file on purpose. Windows blocks PowerShell scripts by default, and you should not have to change that.

**`atlas` is not found?** The installer prints what to do, and the full path that works at once. With uv, run `uv tool update-shell`. Without uv, add `%LOCALAPPDATA%\atlas-app\Scripts` to your user `Path` (Windows settings, search for *environment variables*). Then open a new terminal.

## 3. Set up

```powershell
atlas setup
atlas setup --verify
```

The first creates your home, `%USERPROFILE%\.atlas`, and says what to do next. The second tries everything that needs no model, in a throwaway home, in about a minute. `UNSUPPORTED` stands for the two things above.

Go on with the [five-minute tutorial](quickstart.md), or help us with the [evaluation](windows-evaluation.md).

## 4. Connect an AI tool

```powershell
atlas install claude --dry-run
atlas install claude --apply
```

Or `codex`, `opencode`, `pi`, `antigravity`. The first command only shows the change. The second asks for a code and makes a backup. Then start a new session in the tool. This has not been tried with a real tool on Windows yet, so please [tell us](https://github.com/BillyMRX1/atlas/issues/new?template=4-ai-tool.yml).

## Upgrade, go back, remove

Get the other version into a new folder and run its `.\install.cmd`; it replaces the program and keeps your home. To remove Atlas:

```powershell
atlas uninstall --apply
.\install.cmd --uninstall
```

The first is only needed if you connected an AI tool. Your home stays until you delete `%USERPROFILE%\.atlas` yourself.

## Workers and checks

`atlas run` works with Pi, installed with npm (`npm install -g @earendil-works/pi-coding-agent`, which needs Node.js 22.19 or later), and a model server on 127.0.0.1. `atlas verify` runs the checks of your project there. Codex, Claude and Antigravity as workers stay refused.

Ask what your own computer can do:

```powershell
atlas doctor --system
```

Atlas tries the sandbox once per program start, with a harmless command. Only when it can write in its own folder, and cannot read or write a closed folder, list the user folder, or reach a port of 127.0.0.1, does it say verified. Otherwise Atlas refuses workers and checks and says why. No setting changes that.

### How it is held

You need no administrator rights, no service and nothing extra to install: the sandbox uses Windows' own AppContainer, and a job object ends the run.

Of your files the program sees one folder of its own. It can also read what Windows shows to every app: its own files, some installed programs, and parts of the registry. Do not keep passwords in the registry. Atlas puts a copy of the project in it, also for a worker that only reads, and a copy of Pi and of the tools a check needs. Atlas gives rights only inside this folder, and never changes the rights of your own folders.

There is no network but the one port of the model. A check has no network at all.

When the run ends, is cancelled, or the Atlas process that watches it ends, Windows ends every process of it.

Changes come back as on Linux: [how changes come back](linux.md#5-how-changes-come-back). Refused as well on Windows: links, and names that Windows opens as another file, such as `VENDOR~1` or `con.txt`, or a name that ends with a dot or a space. Letter case does not count for closed folders.

### Limits

- The start is slower than on Linux, because of the copies: seconds to about half a minute for the first one.
- A container may not open the device `nul`, so tools that need it fail. Atlas helps Python; it does not help other tools.
- **Over SSH, or from a Windows service, workers and checks are refused.** Such a session has no desktop, and without one Windows starts no Node and few other programs in a container. Use a terminal on the desktop of the computer. Windows also follows no folder link there that an ordinary user made; Atlas then refuses the link.
- Pi's command tool needs a bash, and a container usually cannot start one. So a worker reads and edits files, but may not run commands.
- A worker has Pi's tools `read`, `ls`, `edit` and `write`, not `grep` and `find`: Pi starts a program for those and reads its answer through a pipe, which a container does not allow to Node. A check whose Node program starts another one that way gets the error `EACCES` at once.
- A file that another program has open cannot be replaced. The run ends with `workspace_conflict` and names the file; the worker's version is kept.
- A check that uses more memory than its limit shows as an error in the program, not as a stopped run.
- A check that must listen on a port is refused.

### What has been seen

On GitHub's own Windows Server 2025 machine, and on one Windows 11 computer (x86-64, Home, a preview build), controlled over SSH with the rights of an ordinary user. There Pi also worked with a real local model: reading, writing, corrections after a failed check, cancelling, and a scheduled run. That session had no desktop, so the test gave its own session the right that a desktop has. Nobody has used it at the desktop of an ordinary Windows 10 or 11 computer yet. If you try it, please [say what you found](https://github.com/BillyMRX1/atlas/issues/new?template=8-evaluation.yml), or take part in the [evaluation](windows-evaluation.md).

## Good to know

- Folders with spaces and other alphabets are fine. Very long paths need Windows' own long path setting.
- A home on a network drive is not reliable. `atlas doctor` warns.
- Windows on ARM: Atlas starts there only if all its packages are available for ARM; this is not tested. The code mode of the MCP server has no package for it.
- If you keep agents or skills in a Git repository, put `* text=auto eol=lf` into its `.gitattributes`. An approval covers exact bytes, and Git may change line ends.
- More: [troubleshooting.md](troubleshooting.md).
