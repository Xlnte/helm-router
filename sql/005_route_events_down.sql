-- sql/005_route_events_down.sql  (HELM-328). Reverses sql/005_route_events.sql. DESTROYS all route-event rows.
-- Dropping the table drops its indexes and the owned sequence. The `helm` schema is left in place (other files use it).
DROP TABLE IF EXISTS helm.route_events;
DROP SEQUENCE IF EXISTS helm.route_events_id_seq;
