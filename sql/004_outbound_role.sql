-- HELM-365: SELECT-only role for the HELM Outbound snapshot. NOT APPLIED by the HELM build.
-- Run as the postgres superuser (the schema owner role has no CREATEROLE: verified 20261105,
-- same as sql/003_lounge_role.sql), once, AFTER 004_outbound_view.sql:
--   sudo -u postgres psql -d <dbname> -v ON_ERROR_STOP=1 -v schema=<your_schema> -v ro_password="$(openssl rand -base64 24)" -f /srv/helm/sql/004_outbound_role.sql
-- (`schema` is the schema that holds v_outbound_latest from 004_outbound_view.sql; the file has no default, a missing -v schema= fails loudly.)
-- then put the same password in <secrets-dir>/helm-outbound.env (owner <operator>, 0600) as
--   HELM_OUTBOUND_RO_DSN=postgresql://helm_outbound_ro:<password>@127.0.0.1:5432/<dbname>
-- Never write the password into a file under any indexed documentation folder (a knowledge index may ingest it).
-- Idempotent: re-running resets the password and re-grants.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'helm_outbound_ro') THEN
    CREATE ROLE helm_outbound_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 2;
  END IF; END $$;
ALTER ROLE helm_outbound_ro PASSWORD :'ro_password';
ALTER ROLE helm_outbound_ro SET statement_timeout = '2s';
ALTER ROLE helm_outbound_ro SET default_transaction_read_only = on;
DO $$ BEGIN EXECUTE format('GRANT CONNECT ON DATABASE %I TO helm_outbound_ro', current_database()); END $$;
GRANT USAGE ON SCHEMA :"schema" TO helm_outbound_ro;
GRANT SELECT ON :"schema".v_outbound_latest TO helm_outbound_ro;
-- The view runs with its owner's rights (the schema owner), so the role needs no grant on
-- <schema>.outbound_pressure, <schema>.run or <schema>.job. Do not add one.
