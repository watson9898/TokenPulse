PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS system_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    provider_type TEXT NOT NULL,
    daily_token_limit INTEGER NOT NULL,
    weekly_token_limit INTEGER NOT NULL,
    daily_request_limit INTEGER NOT NULL,
    weekly_request_limit INTEGER NOT NULL,
    rpm_limit INTEGER NOT NULL,
    tpm_limit INTEGER NOT NULL,
    circuit_state TEXT NOT NULL DEFAULT 'CLOSED',
    cooldown_until TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT NOT NULL,
    account_id TEXT,
    tier INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('RESERVED', 'COMMITTED', 'RELEASED')),
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_pro_tokens_saved INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    diet_tokens_saved INTEGER NOT NULL DEFAULT 0,
    verifier_passed INTEGER,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_ledger_account_time
    ON usage_ledger (account_id, status, created_at);

CREATE INDEX IF NOT EXISTS idx_usage_ledger_corr
    ON usage_ledger (correlation_id);

CREATE TABLE IF NOT EXISTS response_cache (
    cache_key TEXT PRIMARY KEY,
    tier INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    response_body TEXT NOT NULL,
    parsed_json TEXT,
    estimated_tokens INTEGER NOT NULL DEFAULT 0,
    hit_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_response_cache_expires
    ON response_cache (expires_at);

CREATE TABLE IF NOT EXISTS context_caches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL,
    account_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    remote_cache_id TEXT NOT NULL,
    token_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    expires_at TEXT NOT NULL,
    UNIQUE(content_hash, account_id, model_name),
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id TEXT PRIMARY KEY,
    pipeline_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'IN_PROGRESS', 'COMPLETED', 'FAILED')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS pipeline_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    step_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'IN_PROGRESS', 'COMPLETED', 'FAILED')),
    input_payload TEXT,
    output_payload TEXT,
    artifact_path TEXT,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    error_trace TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(run_id, step_name),
    FOREIGN KEY (run_id) REFERENCES pipeline_runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pipeline_steps_run
    ON pipeline_steps (run_id, step_index);

CREATE TABLE IF NOT EXISTS routing_decisions (
    decision_id TEXT PRIMARY KEY,
    correlation_id TEXT NOT NULL,
    prompt_preview TEXT NOT NULL,
    request_payload TEXT,
    stage_used TEXT NOT NULL,
    detected_tier INTEGER NOT NULL,
    confidence REAL NOT NULL,
    recommended_model TEXT NOT NULL,
    mode TEXT NOT NULL,
    approval_status TEXT NOT NULL DEFAULT 'APPROVED',
    user_override_tier INTEGER,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_routing_decisions_status
    ON routing_decisions (approval_status, created_at);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt_hash TEXT NOT NULL UNIQUE,
    scope_hash TEXT NOT NULL,
    tier INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    prompt_preview TEXT NOT NULL,
    embedding_json TEXT NOT NULL,
    invariants_json TEXT NOT NULL,
    response_body TEXT NOT NULL,
    parsed_json TEXT,
    estimated_tokens INTEGER NOT NULL DEFAULT 0,
    hit_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_semantic_cache_lookup
    ON semantic_cache (tier, scope_hash, expires_at);

CREATE TABLE IF NOT EXISTS bandit_arms (
    arm_id TEXT PRIMARY KEY,
    tier INTEGER NOT NULL,
    pulls INTEGER NOT NULL DEFAULT 0,
    total_reward REAL NOT NULL DEFAULT 0.0,
    a_inv_json TEXT NOT NULL,
    b_vec_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS bandit_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT NOT NULL,
    tier INTEGER NOT NULL,
    features_json TEXT NOT NULL,
    reward REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto_telemetry',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_bandit_obs_corr
    ON bandit_observations (correlation_id);
