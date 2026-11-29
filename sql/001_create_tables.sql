-- HELM OpenRouter Monitoring — Schema v1
-- Applied by repository.init_db() on first run.

CREATE TABLE IF NOT EXISTS or_request_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    agent_name TEXT,
    tg_chat_id TEXT,
    tg_chat_name TEXT,
    tg_user TEXT,
    model_name TEXT NOT NULL,
    provider TEXT,
    endpoint TEXT NOT NULL,
    generation_id TEXT,
    route_level TEXT,
    web_search_enabled INTEGER NOT NULL DEFAULT 0,
    web_search_invoked INTEGER NOT NULL DEFAULT 0,
    web_search_requests INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    cost_source TEXT DEFAULT 'response',
    cached INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 1,
    error_text TEXT,
    prompt_preview TEXT
);

CREATE INDEX IF NOT EXISTS idx_or_request_log_ts ON or_request_log(ts);
CREATE INDEX IF NOT EXISTS idx_or_request_log_agent ON or_request_log(agent_name);
CREATE INDEX IF NOT EXISTS idx_or_request_log_date ON or_request_log(substr(ts, 1, 10));

CREATE TABLE IF NOT EXISTS or_daily_state (
    spend_date TEXT PRIMARY KEY,
    total_spend_usd REAL NOT NULL DEFAULT 0,
    next_alert_usd REAL NOT NULL DEFAULT 5,
    total_requests INTEGER NOT NULL DEFAULT 0,
    web_search_enabled_requests INTEGER NOT NULL DEFAULT 0,
    web_search_invoked_requests INTEGER NOT NULL DEFAULT 0,
    total_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    total_completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    credits_remaining_usd REAL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS or_alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    spend_date TEXT NOT NULL,
    threshold_usd REAL NOT NULL,
    total_spend_usd REAL NOT NULL,
    triggering_request_id INTEGER,
    telegram_message_id TEXT,
    FOREIGN KEY(triggering_request_id) REFERENCES or_request_log(id)
);

CREATE TABLE IF NOT EXISTS or_reconciliation_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    spend_date TEXT,
    local_total_spend_usd REAL,
    remote_credits_remaining_usd REAL,
    generation_ids_missing_locally TEXT,
    notes TEXT
);
