# Examples

Made-up names and paths. Copy what you need into the matching file in `~/.atlas/config/` and change it. Each file is checked against its schema by the tests. Files that authorize a provider say so in the first line.

| File | Shows | Goes to |
|---|---|---|
| `providers-minimal.yaml` | nothing authorized: load agents, share skills | `providers.yaml` |
| `providers-cloud-harness.yaml` | Codex as a worker | `providers.yaml` |
| `providers-local.yaml` | one local model | `providers.yaml` |
| `providers-several-local.yaml` | two local servers | `providers.yaml` |
| `providers-hybrid.yaml` | local and cloud workers | `providers.yaml` |
| `projects.yaml` | read-only, writable and excluded projects, with worker policies | `projects.yaml` (better: `atlas projects set`) |
| `verify_profiles.yaml` | checks for Python, Node, Unity, Flutter, Gradle and Rust projects | `verify_profiles.yaml` |
| `commands.yaml`, `schedule-file-digest.yaml` | a registered command and a schedule that uses it | `commands.yaml`; `atlas schedule create` |
| `scheduler.yaml` | scheduler limits and macOS notifications | `scheduler.yaml` |
| `agents/release-manager` | a custom agent | `atlas agents create release-manager --file …` |
| `skills/meeting-summary` | a custom skill | `atlas skills import` |
