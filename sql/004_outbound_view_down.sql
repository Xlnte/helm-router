-- Rollback for 004_outbound_view.sql (run with -v schema=<your_schema>; view only; no data is touched).
DROP VIEW IF EXISTS :"schema".v_outbound_latest;
