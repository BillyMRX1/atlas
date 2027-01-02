# Roadmap

Directions, not promises. There are no dates. What works today is described in the [README](README.md) and the [changelog](CHANGELOG.md).

## Now: 0.5.0 previews

- Fixes from the first evaluations, with a test for each
- Atlas on ordinary Windows and Linux computers, with real AI tools connected
- Apache License 2.0 release preparation (`v0.5.0-alpha.3`; earlier `v0.5.0-alpha.1` and `v0.5.0-alpha.2` predate license selection)

## Before 0.5.0 is stable

- A time of daily use without a serious fault
- Tests on more macOS versions and on Intel Macs
- `python` checks with Python from more sources, such as pyenv
- Clearer messages where people get stuck

## After that

- A second wall for the sandbox on Linux: a filter for system calls
- Faster first start of a worker on Windows
- Codex as a worker on Linux, tried with a real account
- A background service for the scheduler, installed only when asked for
- Signed release provenance (GitHub Artifact Attestations / Sigstore) to unlock fail-closed unattended updates alongside `atlas upgrade` (in development on `0.5.0a4.dev0`)
- Packing one's own agents and skills into a folder to share, and checking one that came from somebody else
- More local worker programs besides Pi

Not planned: accounts, telemetry, or limits on agents, skills or models.
