-- state/scheduler/scheduler.db (0600, dir 0700). Definitions live in schedules/*.yaml, not here.
-- Pragmas are per connection and are set by sched/store.py, not here.

CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);           -- schema version

-- Runtime cursor per schedule. Activation authority is state/schedules/<id>.json (digest-bound), not this row.
CREATE TABLE IF NOT EXISTS schedule_state(
  schedule_id TEXT PRIMARY KEY,
  digest TEXT NOT NULL,                       -- definition digest the cursor was computed for
  paused INTEGER NOT NULL DEFAULT 0,
  pause_reason TEXT,
  next_fire_at INTEGER,                       -- unix seconds UTC; NULL = exhausted / expired
  last_fire_key TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS executions(
  id TEXT PRIMARY KEY,                        -- x_<16 hex>
  schedule_id TEXT NOT NULL,
  fire_key TEXT NOT NULL,                     -- 'local:<wall time>' | 'utc:<epoch>' | 'manual:<nonce>'
  digest TEXT NOT NULL,                       -- exact definition revision
  definition_json TEXT NOT NULL,              -- frozen copy (secret-scanned before activation)
  scheduled_for INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('queued','waiting_resources','waiting_quota','waiting_approval','running',
     'verifying','succeeded','completed_unverified','failed','cancelled','interrupted','skipped','timed_out')),
  reason TEXT,
  priority INTEGER NOT NULL DEFAULT 50,
  not_before INTEGER,                         -- backoff / quota reset
  wait_deadline INTEGER,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT, lease_expires INTEGER,
  fence INTEGER NOT NULL DEFAULT 0,           -- bumped on every claim; stale hosts cannot write
  host_pid INTEGER, host_start_time TEXT,
  started_at INTEGER, ended_at INTEGER,
  UNIQUE(schedule_id, fire_key)               -- the duplicate-execution guard
);
CREATE INDEX IF NOT EXISTS executions_ready ON executions(state, not_before, priority DESC, scheduled_for);

CREATE TABLE IF NOT EXISTS attempts(
  id TEXT PRIMARY KEY,                        -- a_<16 hex>; passed to runner as client_ref
  execution_id TEXT NOT NULL REFERENCES executions(id),
  step_id TEXT NOT NULL,
  n INTEGER NOT NULL,
  phase TEXT NOT NULL CHECK(phase IN ('launching','running','verifying','done')),
  job_id TEXT,                                -- j_... in state/jobs (agent/command) or l_... (loop)
  route_json TEXT,                            -- harness/provider/model actually selected
  routing_reason_json TEXT,                   -- every route considered and why it was taken or passed over
  authorization_json TEXT,                    -- project id, access, policy digests at launch
  child_pgid INTEGER, child_start TEXT,       -- process group a host runs itself (verify, qa), for recovery
  outcome TEXT, error_category TEXT, error TEXT, exit_code INTEGER,
  observed_model TEXT, verification_json TEXT, usage_json TEXT,
  started_at INTEGER, ended_at INTEGER,
  UNIQUE(execution_id, step_id, n)
);

CREATE TABLE IF NOT EXISTS artifacts(
  attempt_id TEXT NOT NULL REFERENCES attempts(id), name TEXT NOT NULL, path TEXT NOT NULL,
  sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(attempt_id, name));

CREATE TABLE IF NOT EXISTS transitions(                     -- append-only audit trail
  seq INTEGER PRIMARY KEY AUTOINCREMENT, execution_id TEXT NOT NULL, ts INTEGER NOT NULL,
  from_state TEXT, to_state TEXT NOT NULL, reason TEXT, actor TEXT NOT NULL, fence INTEGER);

CREATE TABLE IF NOT EXISTS approvals_used(                  -- single use: replay of a grant fails on the primary key
  change_id TEXT PRIMARY KEY, execution_id TEXT NOT NULL, action_digest TEXT NOT NULL, used_at INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS quota_readings(
  account_ref TEXT NOT NULL, pool TEXT NOT NULL, remaining REAL, resets_at INTEGER,
  fetched_at INTEGER, expires_at INTEGER, status TEXT NOT NULL, read_at INTEGER NOT NULL,
  PRIMARY KEY(account_ref, pool));

CREATE TABLE IF NOT EXISTS notifications(
  dedupe_key TEXT PRIMARY KEY, execution_id TEXT, kind TEXT NOT NULL, title TEXT NOT NULL,
  created_at INTEGER NOT NULL, last_sent_at INTEGER, count INTEGER NOT NULL DEFAULT 1, read INTEGER NOT NULL DEFAULT 0);
