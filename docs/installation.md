# Installation

## Requirements

| Need | For |
|---|---|
| macOS with `/usr/bin/sandbox-exec` | everything. Tested on macOS 27 on Apple silicon. Intel Macs and older versions are untested. |
| [uv](https://docs.astral.sh/uv/) | installing. It also provides Python 3.12 or later. |
| git | project status, and installing from a repository |
| Claude Code, Codex, Antigravity, Pi or OpenCode | optional: connecting that tool, or using it as a worker |
| [OpenUsage](https://github.com/robinebers/openusage) | optional: subscription quota readings. Without it, quota counts as unknown. |

## Option 1: as a package

```sh
uv build --wheel
uv tool install dist/atlas_core-0.1.0a1-py3-none-any.whl
atlas version
```

This installs `atlas` and `atlas-mcp`. If your shell cannot find them, run `uv tool update-shell` and open a new terminal.

uv picks the newest dependency versions that the package allows. To use exactly the tested set:

```sh
uv export --frozen --no-dev --no-emit-project -o constraints.txt
uv tool install dist/atlas_core-0.1.0a1-py3-none-any.whl --constraints constraints.txt
```

## Option 2: as managed releases

This keeps several versions side by side, checks every file against a record, and can go back to the previous version. It needs a git clone and installs committed files only.

```sh
uv sync --frozen
bin/atlas runtime install .
bin/atlas runtime list
bin/atlas runtime activate <release-id>
```

`activate` asks for a code in a terminal. The command is then `~/.local/share/atlas/current/bin/atlas`; Atlas does not change your `PATH`.

## Option 3: for development

```sh
uv sync --frozen
bin/atlas version
```

Harnesses cannot be connected to a source checkout, because it changes while you edit it.

## Create your home

```sh
atlas init
atlas doctor
```

The home is `~/.atlas`, or the folder in `ATLAS_HOME`, or the one you name with `atlas --home <folder> …`. See [homes.md](homes.md) for using more than one. `init` refuses a folder that has something in it. The home and the program must be separate folders.

## Environment variables

| Variable | Meaning | Default |
|---|---|---|
| `ATLAS_HOME` | your home (an absolute path); `--home` wins over it | `~/.atlas` |
| `ATLAS_RUNTIME_DIR` | managed releases (option 2) | `~/.local/share/atlas` |
| `ATLAS_COORDINATION_DIR` | locks shared by several homes | `~/.local/state/atlas/coordination` |
| `ATLAS_TARGET_HOME` | the user folder whose tools Atlas configures; for testing | your user folder |
| `ATLAS_CALLER` | which harness is calling | unset |
