# Installation

## Requirements

| Need | For |
|---|---|
| macOS | everything. Tested on macOS 27 on Apple silicon. |
| Linux | everything but Claude and Antigravity as workers; workers and checks need a sandbox that closes here; see [linux.md](linux.md) |
| Windows | everything but Codex, Claude and Antigravity as workers; workers with Pi and checks need a sandbox that closes here; see [windows.md](windows.md) |
| bubblewrap 0.8 or later | workers and checks on Linux only; `atlas doctor --system` says whether it works on this computer |
| [uv](https://docs.astral.sh/uv/), or Python 3.12 to 3.14 | installing. uv brings Python if you have none. |
| Git | getting the source, project status, `atlas review` |
| Claude Code, Codex, Antigravity, Pi or OpenCode | optional: connecting that tool, or using it as a worker |
| [OpenUsage](https://github.com/robinebers/openusage) | optional: subscription quota readings. Without it, quota counts as unknown. |

## The usual way

```sh
git clone --branch v0.5.0-alpha.3 https://github.com/BillyMRX1/atlas.git
cd atlas
sh install.sh
```

On Windows `.\install.cmd`: [windows.md](windows.md). On Linux, what workers and checks need besides this: [linux.md](linux.md). Without Git, take *Source code (zip)* from the [release page](https://github.com/BillyMRX1/atlas/releases).

| | |
|---|---|
| `sh install.sh --plan` | shows what it would do, and does nothing |
| `sh install.sh` | shows the plan, asks, installs. Run from a newer release, it replaces the older Atlas |
| `sh install.sh --yes` | does not ask |
| `sh install.sh --uninstall` | removes the program and keeps your home |
| `--method uv`, `--method venv` | with uv; or into an environment of its own in `~/.local/share/atlas-app` (Windows: `%LOCALAPPDATA%\atlas-app`), on macOS and Linux with links in `~/.local/bin`. Without this, uv is used if you have it |

It installs for your account, in the package versions that were tested ([`scripts/constraints.txt`](../scripts/constraints.txt)). It never changes your shell, your `PATH`, your home or an AI tool, and it leaves other programs called `atlas` alone. If Atlas is already installed with uv, it replaces that one, and the plan says so. Packages are downloaded from PyPI.

Then:

```sh
atlas setup
atlas setup --verify
```

If your shell cannot find `atlas`, the script has printed its full path and what to do.

## By hand

### From a downloaded wheel

The release page has the wheel `atlas_core-<version>-py3-none-any.whl` and `SHA256SUMS`. Compare the checksum first, then use one of these:

```sh
uv tool install atlas_core-<version>-py3-none-any.whl
pipx install atlas_core-<version>-py3-none-any.whl
```

They take the newest dependency versions that the package allows. For the tested ones, add `--constraints scripts/constraints.txt` (uv) from the source of the same release. In the source folder, `uv build --wheel` makes the same package.

### As a plain Python environment

```sh
python3 -m venv atlas-env
atlas-env/bin/python -m pip install --constraint scripts/constraints.txt .
atlas-env/bin/atlas version
```

### Without a network

On a computer of the same kind and with the same Python version, collect the packages, then copy the folder:

```sh
uv export --frozen --no-dev --no-emit-project --no-hashes -o constraints.txt
python3.14 -m pip download -d wheels -c constraints.txt dist/atlas_core-<version>-py3-none-any.whl
```

Write the Python version of the other computer instead of 3.14. Atlas's own wheel must be in `wheels` too.

```sh
uv tool install atlas-core --python 3.14 --prerelease allow --no-index --find-links wheels
```

### An installation that was interrupted

Run the installer again. Your home is not part of the installation. If a package is missing, `atlas` names it.

## Checking for and installing updates

See [upgrading.md](upgrading.md) for manual package upgrades, managed side-by-side releases, and the `atlas upgrade` / `atlas update` command (on development builds after `v0.5.0-alpha.3`). Self-upgrade manages `managed_runtime` installations only; `uv tool`, installer virtual environments, `pipx`, and source checkouts keep their original installation method.

## Checking your computer with the kit

The [release page](https://github.com/BillyMRX1/atlas/releases/tag/v0.5.0-alpha.3) has a kit for each system. It installs Atlas in a temporary folder, runs the sandbox tests, tries the upgrade from the previous release and the way back, and removes everything. Your own `~/.atlas` is not touched, and nothing is sent. Compare the checksum with `SHA256SUMS` first. It needs Python 3.12 or later, or uv, and Python packages from PyPI.

| | |
|---|---|
| Linux | `unzip atlas-verify-linux-0.5.0a3.zip`, then `sh atlas-verify-linux/linux/verify.sh` |
| macOS | `unzip atlas-verify-macos-0.5.0a3.zip`, then `sh atlas-verify-macos/macos/verify.sh` |
| Windows | [windows-evaluation.md](windows-evaluation.md#5-the-sandbox-trial-20-to-30-minutes-mostly-waiting) |

Do not use kits of a development version (`.dev` in the name).

## Several versions side by side (managed releases)

This keeps several versions side by side, checks every file against a record, and can go back to the previous version. It needs a git clone and installs committed files only.

```sh
uv sync --frozen
bin/atlas runtime install .
bin/atlas runtime list
bin/atlas runtime activate <release-id>
```

`activate` asks for a code in a terminal. The command is then `~/.local/share/atlas/current/bin/atlas`; Atlas does not change your `PATH`.

On Windows, write `uv run atlas` for `bin/atlas` in the clone; the command is then `%USERPROFILE%\.local\share\atlas\current\bin\atlas.cmd`. `current` is a junction there, so no administrator is needed. Connect AI tools from a normal installation: several of them cannot start a `.cmd` file.

## For development

```sh
uv sync --frozen
bin/atlas version
```

Harnesses cannot be connected to a source checkout, because it changes while you edit it.

## Create your home

```sh
atlas setup
```

`atlas setup` asks before it creates it; `atlas init` does not ask. The home is `~/.atlas`, or the folder in `ATLAS_HOME`, or the one you name with `atlas --home <folder> …`. See [homes.md](homes.md) for using more than one. `init` refuses a folder that has something in it. The home and the program must be separate folders.

## Environment variables

| Variable | Meaning | Default |
|---|---|---|
| `ATLAS_HOME` | your home (an absolute path); `--home` wins over it | `~/.atlas` |
| `ATLAS_RUNTIME_DIR` | managed releases | `~/.local/share/atlas` |
| `ATLAS_COORDINATION_DIR` | locks shared by several homes | `~/.local/state/atlas/coordination` |
| `ATLAS_TARGET_HOME` | the user folder whose tools Atlas configures; for testing | your user folder |
| `ATLAS_CALLER` | which harness is calling | unset |
