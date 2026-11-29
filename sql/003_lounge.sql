-- sql/003_lounge.sql  (HELM 3.0, brief 20261030, R2 S-13). Postgres 16, existing `helm` schema (owner: the schema owner role).
-- No transaction control in this file (002 convention; review C-12). The caller owns the transaction.
-- Dry run (the schema owner on its database; DDL is transactional, nothing persists): run the file inside an outer
--   transaction that is rolled back, then check to_regclass('helm.lounge_passengers') is absent (brief section 7 C-1).
--   Do not use --single-transaction for the dry run: that commits.
--   (a dev database whose helm schema is owned by postgres cannot be used: no USAGE/CREATE.)
-- Apply:  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f /srv/helm/sql/003_lounge.sql
-- Rollback: sql/003_lounge_down.sql (drops the view and three tables) -- only with HELM_LOUNGE_DB_ENABLED=false;
--   the role is dropped first by sql/003_lounge_role_down.sql (run as postgres).

CREATE SCHEMA IF NOT EXISTS helm;

CREATE TABLE IF NOT EXISTS helm.lounge_passengers (
    id              bigserial PRIMARY KEY,
    ticket          uuid        NOT NULL DEFAULT gen_random_uuid(),   -- HELM sends uuid4 on every insert (writer upserts key on it, C-13); default is a backstop only
    kind            text        NOT NULL CHECK (kind IN ('live','bag')),
    state           text        NOT NULL CHECK (state IN ('queued','held','boarded','served','collected',
                                                          'left','lost','cancelled','expired','parked')),
    priority        smallint    NOT NULL CHECK (priority BETWEEN 1 AND 7),
    lounge          text        GENERATED ALWAYS AS ('P' || priority) STORED,
    agent_id        text,                                              -- NULL = unattributed (HELM-241)
    id_source       text,                                              -- agent_id | user | header | fallback
    app_id          text,
    source_ip       text,
    path            text        NOT NULL,                              -- /route, /v1/chat/completions, /api/chat, /v1/bags ...
    model           text,                                              -- final model (after ctx upgrade)
    tier            text,
    backend         text,                                              -- ollama | tiny | embed | <port>
    task_id         text,                                              -- HELM task_id (joins helm.route_events.raw->>'task_id')
    helm_boot_id    uuid        NOT NULL,                              -- process epoch; restart recovery keys on it
    arrived_at      timestamptz NOT NULL DEFAULT now(),
    deadline_at     timestamptz,                                       -- NULL = none (bags, memory callers)
    deadline_source text,                                              -- header | body | default | none
    boarded_at      timestamptz,
    served_at       timestamptz,
    left_at         timestamptz,
    left_reason     text,                                              -- client_gone | deadline | hold_implicit_max | helm_restart | cancelled | expired
    hold_reason     text,                                              -- last hold: swap_low|psi_high|relief_hold|layer_budget|no_fit|contig
    hold_total_ms   integer     NOT NULL DEFAULT 0,
    gate_wait_ms    integer,
    wr_wait_ms      integer,
    channel         smallint,
    channels        smallint,
    attempts        smallint    NOT NULL DEFAULT 0,                    -- bags: boarding attempts (restart re-queue increments)
    response_status smallint,
    request         jsonb,                                             -- bags only: the submitted body (operator Q3: prompts at rest)
    response        jsonb,                                             -- bags only: the answer, until collected + retention
    callback_url    text,                                              -- bags only; loopback / tailnet only
    callback_state  text,                                              -- NULL | sent | failed
    idempotency_key text,                                              -- bags only; unique per agent_id (N-18)
    error           jsonb,
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS lounge_passengers_ticket_ux ON helm.lounge_passengers (ticket);
CREATE INDEX IF NOT EXISTS lounge_passengers_open_ix
    ON helm.lounge_passengers (kind, priority, arrived_at) WHERE state IN ('queued','held','boarded');
CREATE INDEX IF NOT EXISTS lounge_passengers_arrived_ix ON helm.lounge_passengers (arrived_at);
CREATE INDEX IF NOT EXISTS lounge_passengers_agent_ix ON helm.lounge_passengers (agent_id, arrived_at);
CREATE UNIQUE INDEX IF NOT EXISTS lounge_passengers_idem_ux
    ON helm.lounge_passengers (agent_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS helm.lounge_minutes (                       -- embeds (and any high-volume path) per lounge per minute
    minute          timestamptz NOT NULL,                              -- date_trunc('minute', arrived)
    lounge          text        NOT NULL,
    backend         text        NOT NULL,
    model           text        NOT NULL,
    agent_id        text        NOT NULL DEFAULT '',                   -- '' = unattributed
    arrived         integer     NOT NULL DEFAULT 0,
    served          integer     NOT NULL DEFAULT 0,
    left_count      integer     NOT NULL DEFAULT 0,
    wait_ms_sum     bigint      NOT NULL DEFAULT 0,
    wait_ms_max     integer     NOT NULL DEFAULT 0,
    PRIMARY KEY (minute, lounge, backend, model, agent_id)
);

CREATE TABLE IF NOT EXISTS helm.lounge_boots (                         -- one row per HELM process start; recovery audit
    boot_id         uuid PRIMARY KEY,
    started_at      timestamptz NOT NULL DEFAULT now(),
    version         text,
    lost_live       integer, requeued_bags integer, parked_bags integer
);

-- Least-privilege role for the proxy (operator Q4): NOT in this file. It lives in sql/003_lounge_role.sql, run by the
-- controller as postgres AFTER this file (brief section 8 C-2); the credential is set separately on stdin (C-3), never in a file.
CREATE OR REPLACE VIEW helm.lounge_passengers_v AS          -- everything except prompts/answers/callback/error detail
    SELECT id, ticket, kind, state, priority, lounge, agent_id, id_source, app_id, source_ip, path, model, tier, backend,
           task_id, helm_boot_id, arrived_at, deadline_at, deadline_source, boarded_at, served_at, left_at, left_reason,
           hold_reason, hold_total_ms, gate_wait_ms, wr_wait_ms, channel, channels, attempts, response_status, callback_state,
           idempotency_key, updated_at
      FROM helm.lounge_passengers;
