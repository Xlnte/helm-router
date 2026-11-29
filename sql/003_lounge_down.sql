-- sql/003_lounge_down.sql  (schema owner; R2 S-13). Reverses sql/003_lounge.sql.
-- Run ONLY with HELM_LOUNGE_DB_ENABLED=false, and AFTER sql/003_lounge_role_down.sql (the role's grants
-- reference these objects). No transaction control here: use --single-transaction.
DROP VIEW  IF EXISTS helm.lounge_passengers_v;
DROP TABLE IF EXISTS helm.lounge_passengers;
DROP TABLE IF EXISTS helm.lounge_minutes;
DROP TABLE IF EXISTS helm.lounge_boots;
