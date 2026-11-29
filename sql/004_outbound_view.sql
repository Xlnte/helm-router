-- HELM-365: read contract for the HELM Outbound panel. NOT APPLIED by the HELM build.
-- The operator applies it as the schema owner (the role that owns the tables; DSN from the operator's secrets file):
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -v schema=<your_schema> -f sql/004_outbound_view.sql
-- One row per destination for the newest OLB run, plus the generic client/job columns
-- the panel needs. No table change. A second client adds its own view with the same columns.
--
-- Job link (review F-1, verified live 20261105): <schema>.run has NO job_id column and
-- <schema>.outbound_pressure.run_id is a run id, NOT a job id (run 79 vs job 1 on the live box).
-- The link that exists is <schema>.run.config->'jobs', a JSON array of {"job_id": N, ...}.
-- job_label = run.kind plus the job names reached through that array; a run without a
-- parsable jobs array gets kind only; an unknown run gets NULL. Never join job on run_id.
CREATE OR REPLACE VIEW :"schema".v_outbound_latest AS
WITH latest AS (
    SELECT run_id FROM :"schema".outbound_pressure ORDER BY at DESC LIMIT 1
), newest AS (
    SELECT DISTINCT ON (p.dest) p.*
      FROM :"schema".outbound_pressure p
      JOIN latest l ON l.run_id = p.run_id
     ORDER BY p.dest, p.at DESC
), run_jobs AS (
    SELECT r.run_id, r.kind,
           string_agg(j.name, ', ' ORDER BY j.job_id) AS job_names
      FROM :"schema".run r
      JOIN latest l ON l.run_id = r.run_id
      LEFT JOIN LATERAL jsonb_array_elements(
             CASE WHEN jsonb_typeof(r.config->'jobs') = 'array' THEN r.config->'jobs'
                  ELSE '[]'::jsonb END) e ON true
      LEFT JOIN :"schema".job j
             ON j.job_id = CASE WHEN e->>'job_id' ~ '^[0-9]+$' THEN (e->>'job_id')::bigint END
     GROUP BY r.run_id, r.kind
)
SELECT (:'schema')::text               AS client,
       n.run_id::text                AS job_id,
       CASE WHEN rj.run_id IS NULL THEN NULL
            ELSE rj.kind || COALESCE(' ' || rj.job_names, '') END::text AS job_label,
       n.at, n.dest, n.state,
       n.queued_p1, n.queued_p2, n.queued_p3, n.queued_p4,
       n.inflight, n.granted, n.refused, n.wait_p50_ms, n.wait_p95_ms,
       n.http_2xx, n.http_403, n.http_429, n.http_5xx, n.transport_err, n.challenge,
       n.gap_s, n.concurrency, n.breaker, n.hold_until, n.reason, n.paid_usd
  FROM newest n
  LEFT JOIN run_jobs rj ON rj.run_id = n.run_id;
