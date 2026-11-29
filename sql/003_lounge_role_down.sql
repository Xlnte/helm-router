-- sql/003_lounge_role_down.sql  (run as postgres; R2 S-13). Reverses sql/003_lounge_role.sql.
-- Run BEFORE sql/003_lounge_down.sql. `GRANT USAGE ON SCHEMA helm` to bi_ro predates this release and is not touched.
REVOKE ALL ON helm.lounge_passengers, helm.lounge_minutes, helm.lounge_boots, helm.lounge_passengers_v FROM helm_lounge, bi_ro;
REVOKE ALL ON SEQUENCE helm.lounge_passengers_id_seq FROM helm_lounge;
REVOKE USAGE ON SCHEMA helm FROM helm_lounge;
DO $$ BEGIN EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM helm_lounge', current_database()); END $$;
DROP ROLE IF EXISTS helm_lounge;
