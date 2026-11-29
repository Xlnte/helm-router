-- sql/005_route_events.sql  (HELM-328). helm.route_events: one row per route-log event, written by telemetry/ingest.py
-- (column list there: ts,event,classification,tier,model,agent_id,priority,status,gpu_blocked,latency_ms,tokens_prompt,
-- tokens_completion,source_ip,raw) and read by status/null_events.py and dashboards. Taken from the live table's
-- schema-only dump, so a fresh install matches a long-running one: same columns, bigint id fed by a sequence, primary
-- key, five indexes (two on ts, one of them partial for routable events).
-- Idempotent; no transaction control, no owner or role names (the caller owns the transaction and the grants).
-- Apply:  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction -f sql/005_route_events.sql
-- Rollback: sql/005_route_events_down.sql (drops the table and its data).

CREATE SCHEMA IF NOT EXISTS helm;

CREATE SEQUENCE IF NOT EXISTS helm.route_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE IF NOT EXISTS helm.route_events (
    id bigint NOT NULL DEFAULT nextval('helm.route_events_id_seq'::regclass),
    ts timestamp with time zone NOT NULL,
    event text,
    classification text,
    tier text,
    model text,
    agent_id text,
    priority integer,
    status integer,
    gpu_blocked boolean,
    latency_ms numeric,
    tokens_prompt integer,
    tokens_completion integer,
    source_ip text,
    raw jsonb,
    CONSTRAINT route_events_pkey PRIMARY KEY (id)
);

ALTER SEQUENCE helm.route_events_id_seq OWNED BY helm.route_events.id;

CREATE INDEX IF NOT EXISTS route_events_class_idx ON helm.route_events USING btree (classification);
CREATE INDEX IF NOT EXISTS route_events_model_idx ON helm.route_events USING btree (model);
CREATE INDEX IF NOT EXISTS route_events_routable_ts_idx ON helm.route_events USING btree (ts DESC) WHERE (event = ANY (ARRAY['route'::text, 'legacy_route'::text]));
CREATE INDEX IF NOT EXISTS route_events_tier_idx ON helm.route_events USING btree (tier);
CREATE INDEX IF NOT EXISTS route_events_ts_idx ON helm.route_events USING btree (ts DESC);
