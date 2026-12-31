# Optional Project Continuity (`.ai/tasks.json`)

Atlas Continuity is **optional**, **file-based**, **removable**, and **off by default**. No database, daemon, cloud service, account, or extra model is required.

## Modes (`config/policy.yaml`)

```yaml
continuity:
  mode: "off"        # "off" (default) | manual | auto (quote "off" in YAML)
  lease_seconds: 1800
  compact_bytes: 6000
```

- `"off"`: zero writes, zero hooks, zero overhead. `atlas handoff resume` returns ordinary `.ai/handoff.md`.
- `manual`: enables `checkpoint`, deterministic verification, authoritative private lease state, graceful transfer, recovery handoff, and strictly read-only `handoff resume`.
- `auto`: manual commands plus best-effort execution metadata recording into an **existing** `.ai/tasks.json` (never altering leases, decisions, budgets, or acceptance state; never mapping exit `0` to `verified` or `accepted`).

## Authoritative private ownership & MCP split

Private Atlas state (`state/continuity/<hash>.json`, `0o600`) is **solely authoritative** for lease identity, generation, owner, expiration, and pending handoff acceptance. Project-local `.ai/tasks.json` is an untrusted mirror; any divergence triggers `ownership_inconsistency` (fail closed until `owner_authorized` recovery).

- **Session-bound credentials (zero token handling for models):**
  - Persistent MCP gateways retain lease credentials strictly in trusted gateway memory (`gateway_memory`) and **never** return raw `lease_token` in `TextContent` or `structured_content`.
  - Short-lived MCP subprocesses and CLI calls sharing a launcher-generated `ATLAS_CONTINUITY_SESSION` (16–128 chars, set in process env, never in model text) bind credentials under private Atlas state (`state/continuity/sessions/<hash>.json`, `0o600`).
  - CLI calls without `ATLAS_CONTINUITY_SESSION` bind to `(caller, ppid, parent_start_time)` — never to a harness name alone.
  - Competing launches receive a different session id and fail closed with `planner_conflict`.
  - Redaction parity: `gateway.py` applies the exact same key-value redaction rules to both `TextContent` and `structured_content`. Passing a literal `"[REDACTED]"` placeholder fails immediately with `credential_redacted` and actionable recovery guidance (never wait for lease expiry).
- **Read-only inspection (`"read"`):** `atlas_handoff_resume` / `atlas handoff resume` — never mutates state. Reports `ownership_status` (`available`, `graceful_transfer_available`, `pending_acceptance`, `credential_unavailable`, `session_disconnected`, `lease_expired`, `owner_recovery_required`), `caller_holds_bound_lease`, `can_graceful_transfer`, and `recovery_guidance`.
- **Claim / accept pending handoff (`"write"`, denied to `--agent` workers):** `atlas_continuity_claim` / `atlas --caller <h> handoff resume --claim` — claims an available lease or accepts a pending handoff addressed to `<h>` without pasting tokens into AI prompts.
- **Checkpoint / verify / accept / transfer (`"write"`):** `atlas_checkpoint(action=...)` / `atlas checkpoint` / `atlas handoff resume --transfer`.
- **No writes while `pending_acceptance` is `true`:** `transfer()` and `recover()` immediately invalidate the outgoing planner's token and clear all stored session bindings. All mutations (`checkpoint`, `verify`, `accept`, `transfer`) are refused until the destination harness calls `claim()`.
- **Objective semantics:** `objective.original` is immutable once set. `objective.current` holds the overall project objective (must match `original` at `revision: 1`; increment `revision >= 2` for authorized project scope changes). Put individual planner assignments in `tasks[]` and `next_action`.
- **Expected artifacts:** each item in `tasks[].expected_artifacts` must be an object (e.g. `{"path": "calc.py", "format": "file"}`), never a bare string.
- **Recovery without original planner:** `--recover expired` (only after authoritative private `lease_until` passes) or `--recover owner` (interactive TTY, non-worker only; reconciles inconsistencies).

## Removal

Set `continuity: {mode: "off"}` in `config/policy.yaml`, remove `.ai/tasks.json` (and optionally `state/continuity/`), or delete `core/atlas_core/continuity.py`. Ordinary Atlas continues unchanged.
