# Security policy

## Scope

HELM is a local service. By default it binds to loopback (`127.0.0.1:18790`) and has **no end-user authentication**:
anyone who can reach the port can use every model behind it, read every status endpoint and reload the configuration
(`/reload`). Forced-model and isolation changes need the bearer token in `HELM_FORCED_MODEL_TOKEN` and are refused when
it is unset; isolation changes are also loopback-only. Treat the network it listens on as the trust boundary. Do not expose it to the internet.

Secrets (a chat-bot token, a Postgres URL, cloud provider keys) belong only in the environment file the systemd unit
reads (mode 600, owned by the service user), never in `helm.conf`, `helm-routes.yaml` or git.

## Reporting a problem

Report a vulnerability privately through GitHub's private vulnerability reporting:
<https://github.com/Xlnte/helm-router/security/advisories/new>. Please do not open a public issue for it.

Include the HELM version (`VERSION`), what you did, and what happened. Only the latest release gets fixes.
