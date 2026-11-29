# Ollama pools (HELM-219)

Extra `ollama serve` processes on the same binary and model store as `ollama.service`, each with
its own `OLLAMA_NUM_PARALLEL`. HELM stays the only scheduler: a tier in `helm-routes.yaml` may carry

    base_url: http://127.0.0.1:11535   # loopback only
    backend: tiny                      # label: ThermalGate scope + HELM_THERMAL_LIMIT_<ZONE>_<LABEL>

Absent fields = the global Ollama (11434), unchanged. No gateway (the ChatGPT `harness/app.py`
was rejected).

| Pool | Port | Parallel | Per-slot ctx | State |
|---|---|---|---|---|
| tiny | 11535 | 6 | 16384 | deploy (HELM-219) |
| large | 11536 | 2 | 32768 | written, NOT enabled |
| xl | 11537 | 1 | 65536 | written, NOT enabled |

Install: `/etc/ollama/pool-<name>.env` + `/etc/systemd/system/ollama-pool@.service`.
Deploy and rollback: `deploy/20261008_HELM218_219_DEPLOY.sh`.
