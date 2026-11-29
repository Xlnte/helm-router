-- Rollback for 004_outbound_role.sql. Run as the postgres superuser:
--   sudo -u postgres psql -d <dbname> -v ON_ERROR_STOP=1 -v schema=<your_schema> -f /srv/helm/sql/004_outbound_role_down.sql
REVOKE SELECT ON :"schema".v_outbound_latest FROM helm_outbound_ro;
REVOKE USAGE ON SCHEMA :"schema" FROM helm_outbound_ro;
DO $$ BEGIN EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM helm_outbound_ro', current_database()); END $$;
DROP ROLE IF EXISTS helm_outbound_ro;
