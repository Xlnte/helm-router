-- sql/003_lounge_role.sql  (HELM 3.0, R2 S-13; run as postgres:
--   sudo -u postgres psql -d <dbname> -v ON_ERROR_STOP=1 --single-transaction -f ...)
-- The CONNECT grant uses current_database(): apply connected to the database that holds the `helm` schema.
-- Idempotent. The role's credential is NOT here: brief section 8 C-3 sets it on stdin.
-- LOGIN with no credential cannot authenticate over TCP (scram).
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'helm_lounge') THEN
    CREATE ROLE helm_lounge LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 8;
  END IF; END $$;
-- HELM-427: the reporting role bi_ro was assumed to exist (it predates this release on the reference box).
-- Create it when missing (NOLOGIN, no credential, generic) so a fresh install can run the GRANT below;
-- an existing bi_ro is left untouched. The operator ALTERs it to LOGIN with a credential if a BI tool needs one.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bi_ro') THEN
    CREATE ROLE bi_ro NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF; END $$;
DO $$ BEGIN EXECUTE format('GRANT CONNECT ON DATABASE %I TO helm_lounge', current_database()); END $$;
GRANT USAGE ON SCHEMA helm TO helm_lounge;
GRANT SELECT, INSERT, UPDATE, DELETE ON helm.lounge_passengers, helm.lounge_minutes TO helm_lounge;  -- DELETE: hourly retention (C-12)
GRANT SELECT, INSERT, UPDATE ON helm.lounge_boots TO helm_lounge;
GRANT USAGE ON SEQUENCE helm.lounge_passengers_id_seq TO helm_lounge;
GRANT USAGE ON SCHEMA helm TO bi_ro;
GRANT SELECT ON helm.lounge_passengers_v, helm.lounge_minutes, helm.lounge_boots TO bi_ro;  -- view, not the base table (Q3, operator ruling D)
ALTER ROLE helm_lounge SET statement_timeout = '5s';
ALTER ROLE helm_lounge SET application_name = 'helm-lounge';
