-- HELM-114 (2026-09-05): benchmark run + observed-model history.
-- Postgres, existing `helm` schema (schema owner). Applied by hand on deploy:
--   psql "$POSTGRES_URL" -f /srv/helm/sql/002_bench_runs.sql
-- Written by telemetry/ingest.py from `helm_isolation_run` events in
-- /var/log/helm/route.jsonl (emitted by helm-proxy-v2.py at deactivate/expiry).
-- Retention is a ROW-COUNT fuse, inline in ingest.py (HELM_BENCH_RUNS_KEEP,
-- default 5000 = decades at the observed cadence): a runaway harness cannot
-- fill the disk. Not a trigger (per-INSERT cost, invisible logic), not a timer
-- (a fifth unit to fail silently). Scale, for proportion: helm.route_events is
-- ~3.9 M rows / 1.9 GB with NO retention — this table is five orders smaller.

CREATE SCHEMA IF NOT EXISTS helm;

CREATE TABLE IF NOT EXISTS helm.bench_runs (
    id                  bigserial PRIMARY KEY,
    ts                  timestamptz NOT NULL,
    run_id              text NOT NULL,
    bench_key           text,
    mode                text,                 -- TESTING | OFF | TRAFFIC
    exit_code           integer,
    wall_seconds        integer,
    isolation_verified  boolean,              -- THE validity verdict; never NULL from the proxy
    blocked_total       bigint,
    exempt_total        bigint,
    raw                 jsonb                 -- the full helm_isolation_run event
);
CREATE INDEX IF NOT EXISTS bench_runs_ts_idx ON helm.bench_runs (ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS bench_runs_run_id_idx ON helm.bench_runs (run_id);

-- One row per (run, model). THIS is the benchmarked-model-name history:
-- "when did we last benchmark <model>, and what did the box look like?"
CREATE TABLE IF NOT EXISTS helm.bench_run_models (
    id          bigserial PRIMARY KEY,
    run_pk      bigint NOT NULL REFERENCES helm.bench_runs(id) ON DELETE CASCADE,
    model       text NOT NULL,
    first_ts    timestamptz,
    last_ts     timestamptz,
    samples     integer,
    provenance  text NOT NULL DEFAULT 'observed'   -- observed | declared
);
CREATE INDEX IF NOT EXISTS bench_run_models_model_idx ON helm.bench_run_models (model);
CREATE INDEX IF NOT EXISTS bench_run_models_run_idx   ON helm.bench_run_models (run_pk);
