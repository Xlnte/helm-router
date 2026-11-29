-- sql/006_telemetry_tables.sql  (HELM-328). The four remaining telemetry tables, from the live schema-only dump:
-- helm.eviction_events, helm.pressure_samples (written by telemetry/ingest.py), helm.ingest_state (its byte-offset
-- bookmark per log source) and helm.residency_snapshots (telemetry/residency_poll.py). Same style as 005: idempotent,
-- no transaction control, no owner or role names (the caller owns the transaction and the grants).
-- Apply:  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f sql/006_telemetry_tables.sql
-- Rollback: sql/006_telemetry_tables_down.sql (drops the four tables and their data).

CREATE SCHEMA IF NOT EXISTS helm;

CREATE SEQUENCE IF NOT EXISTS helm.eviction_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE IF NOT EXISTS helm.eviction_events (
    id bigint NOT NULL DEFAULT nextval('helm.eviction_events_id_seq'::regclass),
    ts timestamp with time zone NOT NULL,
    victim_model text,
    bytes_freed bigint,
    reason text,
    drained boolean,
    for_model text,
    raw jsonb,
    CONSTRAINT eviction_events_pkey PRIMARY KEY (id)
);

ALTER SEQUENCE helm.eviction_events_id_seq OWNED BY helm.eviction_events.id;

CREATE INDEX IF NOT EXISTS eviction_ts_idx ON helm.eviction_events USING btree (ts DESC);

CREATE SEQUENCE IF NOT EXISTS helm.pressure_samples_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE IF NOT EXISTS helm.pressure_samples (
    id bigint NOT NULL DEFAULT nextval('helm.pressure_samples_id_seq'::regclass),
    ts timestamp with time zone NOT NULL,
    state text,
    gpu_util numeric,
    inflight integer,
    raw jsonb,
    CONSTRAINT pressure_samples_pkey PRIMARY KEY (id)
);

ALTER SEQUENCE helm.pressure_samples_id_seq OWNED BY helm.pressure_samples.id;

CREATE INDEX IF NOT EXISTS pressure_ts_idx ON helm.pressure_samples USING btree (ts DESC);

CREATE SEQUENCE IF NOT EXISTS helm.residency_snapshots_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE IF NOT EXISTS helm.residency_snapshots (
    id bigint NOT NULL DEFAULT nextval('helm.residency_snapshots_id_seq'::regclass),
    ts timestamp with time zone NOT NULL,
    model text,
    size_mb numeric,
    context integer,
    processor text,
    keep_alive text,
    raw jsonb,
    CONSTRAINT residency_snapshots_pkey PRIMARY KEY (id)
);

ALTER SEQUENCE helm.residency_snapshots_id_seq OWNED BY helm.residency_snapshots.id;

CREATE INDEX IF NOT EXISTS residency_ts_idx ON helm.residency_snapshots USING btree (ts DESC, model);

CREATE TABLE IF NOT EXISTS helm.ingest_state (
    source text NOT NULL,
    byte_offset bigint NOT NULL DEFAULT 0,
    updated_at timestamp with time zone,
    CONSTRAINT ingest_state_pkey PRIMARY KEY (source)
);
