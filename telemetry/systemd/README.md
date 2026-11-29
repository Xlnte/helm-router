# Telemetry timers (reference deployment only)

The reference deployment runs timers for the scripts in `telemetry/`. They are **not installed by
`deploy/install.sh`**: they execute scripts that depend on a company census database (set `HELM_CENSUS_TABLE`, default `census.systems`) and a Postgres
DSN that a stranger's box does not have. Use this table to write your own units if you have equivalents.

| Unit | Schedule | Runs |
|---|---|---|
| `helm-priorities-sync` | boot + 300 s, then hourly | `telemetry/helm_priorities_sync.py --apply --reload --live <config-dir>/helm-priorities.yaml` (HELM-90) |
| `helm-caller-registry-check` | daily 09:15 UTC | `telemetry/caller_registry_check.py` (HELM-110); exit 2 is a success code (drop-in `SuccessExitStatus=2`) |
| `census-helm-apps-sync` | daily 05:00 | an external census-to-`helm-apps.yaml` sync script (not in this repository) |
| ingest / residency pollers | every 60 s / 2 min | `telemetry/ingest.py`, `telemetry/residency_poll.py` |

The scripts read a DSN from `POSTGRES_URL` or from the file named by `HELM_TELEMETRY_ENV_FILE`
(default `/etc/helm/telemetry.env`, mode 600, never committed). `telemetry/ingest.py` and `status/null_events.py` read the
variable `HELM_TELEMETRY_DSN` from that file; set `HELM_TELEMETRY_DSN_VAR=<name>` in the unit environment to use another
variable name. `telemetry/helm_priorities_sync.py` reads the census table named by `HELM_CENSUS_TABLE` (`schema.table`,
default `census.systems`, validated as an SQL identifier). `telemetry/helm_priorities_sync.py` reads its overlay from
`telemetry/helm_priorities_overlay.yaml`, falling back to the shipped `.yaml.example`.
