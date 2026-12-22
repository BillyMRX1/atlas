# Roadmap

Directions, not promises. There are no dates. What works today is described in the [README](README.md) and the [changelog](CHANGELOG.md).

## 0.1.0-alpha.1

The first public version: agents, skills, MCP gateway, delegated runs, sandboxed checks, schedules and staged changes on macOS.

Before it is published: a license, chosen by the owner.

## 0.1.x: reliable for early users

- Fixes from the first reports, with a test for each
- Tests on more macOS versions and on Intel Macs
- `python` checks with Python from more sources, such as pyenv
- Clearer messages where people get stuck

## 0.2.x: easier to live with

- A background service for the scheduler, installed only when asked for
- Packing one's own agents and skills into a folder to share, and checking one that came from somebody else
- Connecting tools whose settings are not in the standard folder

## 0.3.x: easier to extend

- One place to describe a worker type. Today its command and its output reader are built into the runner
- Documented, stable formats for what an extension may rely on
- More local worker programs besides Pi

## Later

- Linux, if workers can be isolated there as strictly as on macOS
- A sandbox for desktop application checks

Not planned: accounts, telemetry, or limits on agents, skills or models.
