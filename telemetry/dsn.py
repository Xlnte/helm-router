"""HELM-413: the one DSN resolution the telemetry scripts share (ingest.py, residency_poll.py, helm_priorities_sync.py).

Order: env POSTGRES_URL; else the line `<var>=` in the file named by HELM_TELEMETRY_ENV_FILE
(default /etc/helm/telemetry.env), where <var> is HELM_TELEMETRY_DSN_VAR (default HELM_TELEMETRY_DSN, HELM-408);
else, for a box whose file still carries the historical key, `POSTGRES_URL=` from the same file.
Returns None when nothing is found: each caller raises its own error type."""
import os
import sys


def find_dsn(env_file=None):
    u = os.environ.get("POSTGRES_URL")
    if u:
        return u
    path = env_file or os.environ.get("HELM_TELEMETRY_ENV_FILE", "/etc/helm/telemetry.env")
    var = os.environ.get("HELM_TELEMETRY_DSN_VAR", "HELM_TELEMETRY_DSN")
    keys = [var] + (["POSTGRES_URL"] if var != "POSTGRES_URL" else [])
    with open(path) as f:
        lines = f.read().splitlines()
    for key in keys:
        for line in lines:
            if line.startswith(key + "="):
                if key != var:
                    print(f"helm telemetry: {var} not set in {path}; falling back to the historical key {key} "
                          f"(add {var}= to the file to silence this)", file=sys.stderr)
                return line.split("=", 1)[1].strip()
    return None
