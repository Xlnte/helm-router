-- sql/006_telemetry_tables_down.sql  (HELM-328). Reverses sql/006_telemetry_tables.sql. DESTROYS the rows. The `helm` schema stays.
DROP TABLE IF EXISTS helm.eviction_events;
DROP TABLE IF EXISTS helm.pressure_samples;
DROP TABLE IF EXISTS helm.residency_snapshots;
DROP TABLE IF EXISTS helm.ingest_state;
DROP SEQUENCE IF EXISTS helm.eviction_events_id_seq;
DROP SEQUENCE IF EXISTS helm.pressure_samples_id_seq;
DROP SEQUENCE IF EXISTS helm.residency_snapshots_id_seq;
