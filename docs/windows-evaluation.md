# Evaluating Atlas on Windows

Thank you for trying it. This takes about 30 minutes and needs no model, no account and no key. Nothing here touches your own projects. You can stop anywhere; what you did until then is useful too.

Atlas's own tests run on Windows machines at GitHub. What they cannot show is how it goes for a person with a normal computer. That is your part.

## 1. Install (10 minutes)

Choose one, and note the time:

- **With your AI tool:** the prompt in the [README](../README.md#install-with-your-ai-coding-agent)
- **By hand:** [windows.md](windows.md)

## 2. The automatic part (2 minutes)

```powershell
atlas setup --verify --report atlas-report.json
```

It tries all of this in a throwaway home: starting, help, creating a home, an agent, a skill, skill dependencies, project permissions, approvals, finding AI tools, providers, the MCP server, handoffs, the scheduler, diagnostics, and that a worker is refused when it cannot be confined.

| Word | Meaning |
|---|---|
| `PASSED` | tried here, and right |
| `FAILED` | tried here, and wrong. Please report it |
| `BLOCKED` | could not be tried here |
| `UNSUPPORTED` | Atlas does not offer this here, and said so |
| `NOT TESTED` | needs you, a model or an account |

"A worker that could not be confined is refused: `PASSED`" means that the protection works.

The report stays on your computer. Atlas replaces no file: a second run needs another file name. It has no keys, and your user name, computer name and folders are replaced. Please read it before you pass it on.

## 3. The part that needs you (15 minutes)

Do the [five-minute tutorial](quickstart.md). It has what the automatic part cannot do: approving a change as a person. Then try what interests you:

| Try | What should happen |
|---|---|
| Answer an approval with a wrong code | "not approved; nothing changed" |
| Register a project folder with spaces or `ä`, `日本` in its name | it works |
| `atlas gui` | a page opens on your computer only; it can do most of what the commands do |
| `atlas install <your tool> --dry-run` | you see which files would change, and nothing changes |
| The same with `--apply`, then a new session: *"list my Atlas agents"* | your agents are listed. `atlas uninstall <your tool> --apply` takes it back |
| `atlas run code-reviewer --provider codex --task "hello"` | a refusal that explains itself: Codex is not allowed as a worker on Windows, and no setting gets around it. With Pi and a model server on 127.0.0.1 a worker runs instead: [windows.md](windows.md#workers-and-checks) |

## 4. Upgrade and remove (3 minutes)

```powershell
.\install.cmd
atlas agents list
.\install.cmd --uninstall
```

Run it in the folder that you downloaded. The first replaces Atlas with itself, as an upgrade would; your agents must still be there. After the last one, `atlas` is gone and `%USERPROFILE%\.atlas` is still there. Delete that folder if you do not want to keep it.

## 5. The sandbox trial (20 to 30 minutes, mostly waiting)

Atlas has a sandbox for Windows. It turns itself on only where a short trial on your own computer shows that it closes; otherwise Atlas refuses workers and checks ([windows.md](windows.md#workers-and-checks)). It was tried on GitHub's machines and on one Windows 11 computer, there also in the desktop session, but on no other ordinary computer yet. The kit tries it on yours: download `atlas-verify-windows-0.5.0a2.zip` and `SHA256SUMS` from the [release page](https://github.com/BillyMRX1/atlas/releases/tag/v0.5.0-alpha.2), and compare the line of the kit in `SHA256SUMS` with

```powershell
Get-FileHash atlas-verify-windows-0.5.0a2.zip
```

Unpack the whole ZIP, open the new folder and double-click **`START-HERE.cmd`**. The window stays open at the end.

If you are logged in at the desktop of that computer and connected to it over SSH with the same account, you can start it from there instead:

```bat
START-HERE.cmd --at-desktop
```

Windows' own Task Scheduler then runs the check once in the desktop session, a window opens there, and the output also comes back to you. It needs no password and no administrator, and the task is removed at the end. If nobody is logged in, it says so and does nothing. The double-click shows one thing more: whether Windows warns about a file from the internet.

It needs Python 3.12 or later, or [uv](https://docs.astral.sh/uv/getting-started/installation/). Without [Node.js](https://nodejs.org) the part with the real Pi is left out. It brings [Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) and two search programs, in a temporary folder, and works with harmless files of its own. Only one lies elsewhere: a small new file `atlas-cage-probe-` with 32 random characters in your user folder, to see that the sandbox cannot read it. The kit never writes over a file that is there, and removes only the one it made. At the end it looks whether a folder, a program or a sandbox of its own was left, and says so in the line **the check left nothing behind**. It needs no administrator and no model. It runs the same sandbox tests as GitHub's machine: files, network, processes, workers, checks and schedules, and the real Pi with a stand-in for the model.

Look at the two lines **the sandbox keeps what it must** and **the real Pi works in the sandbox**. `PASSED`, `FAILED` and `BLOCKED` are all useful answers. At the end the program names a zip file with the evidence. It carries no user name and no computer name, but look into it yourself. Then tell us in the form below what it said; the form is public, so attach the file only if you want everybody to see it.

## 6. Tell us

**[Fill in the evaluation form](https://github.com/BillyMRX1/atlas/issues/new?template=8-evaluation.yml)**, or send the answers to the person who invited you. The form is public.

1. How easy was the installation, and how long did it take?
2. Did the installation with an AI tool work?
3. Was it clear what Atlas is for?
4. Were the limits clear before you met them?
5. Did the documentation match what happened?
6. Did error messages say what to do?
7. What was most useful? What was missing?
8. Would you keep using it? What would you change?
