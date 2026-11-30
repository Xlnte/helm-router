"""HELM config-file path resolution (INFRA-464, 20261019).

Why this exists: until 2.24 every HELM config default pointed into the service
user's home directory (<old-home>/helm.conf, helm-routes.yaml, ...). INFRA-464
moves all HELM config out of that directory into <install dir>/config (secrets go
to <secrets-dir>/helm-proxy.env, never into a config file and never into git).

Resolution order for every config file, most specific first:

  1. the file's own env var (HELM_CONF, HELM_ROUTES, ...)        -- unchanged
  2. $HELM_CONFIG_DIR/<name>  (HELM_CONFIG_DIR default <install dir>/config, HELM-494)
  3. LEGACY: $HELM_LEGACY_CONFIG_DIR/<name>, ONLY if HELM_LEGACY_CONFIG_DIR is
     set, (2) does not exist and (3) does. Unset (the default, HELM-408 D11)
     disables this step: no legacy read, nothing recorded. Deprecated
     (one-release fallback). Every legacy hit is recorded in
     ``legacy_in_use()`` and printed once, so a proxy still reading from the
     old directory is visible, not silent. The shell helpers
     (scripts/helm-warm.sh, scripts/helm-digest.sh) read the same key.

Stdlib only; importable from helm-proxy-v2.py, telemetry scripts and tests.
"""
from __future__ import annotations

import os
import sys
from typing import Callable, Mapping, Optional

# HELM-494 L2: the install directory is the parent of lib/ (this file's directory), not a fixed path.
HELM_HOME = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
DEFAULT_CONFIG_DIR = os.path.join(HELM_HOME, "config")
# Log files default beside HELM_LOG; with HELM_LOG unset, here.
DEFAULT_LOG_DIR = "/var/log/helm"
# HELM-408 D11: the legacy directory is configuration, not a code default. Empty = step 3 off.
LEGACY_DIR_ENV = "HELM_LEGACY_CONFIG_DIR"

# env var -> file name. Order is the order helm-proxy-v2.py loads them.
FILES: dict[str, str] = {
    "HELM_CONF": "helm.conf",
    "HELM_ROUTES": "helm-routes.yaml",
    "HELM_PRIORITIES": "helm-priorities.yaml",
    "HELM_APPS": "helm-apps.yaml",
    "HELM_MODEL_PRICES": "helm-model-prices.yaml",
    "HELM_FORCED_MODEL_STATE": "helm-state.json",
    "HELM_AGENT_FLAGS": "agent-flags.yaml",
}

_legacy_hits: list[str] = []


def config_dir(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return (env.get("HELM_CONFIG_DIR") or DEFAULT_CONFIG_DIR).rstrip("/") or "/"


def log_dir(environ: Optional[Mapping[str, str]] = None) -> str:
    """HELM-494 L2: the directory of HELM_LOG, or DEFAULT_LOG_DIR when HELM_LOG is unset or has no directory.
    Default paths for incident logs, spools and audit files are built from this, so one HELM_LOG moves them all.
    A bare file name (``route.jsonl``) means the working directory, as it does for the route log itself."""
    env = os.environ if environ is None else environ
    log = (env.get("HELM_LOG") or "").strip()
    if not log:
        return DEFAULT_LOG_DIR
    return os.path.dirname(log) or "."   # a bare file name is written in the working directory; so are its siblings


def route_log(environ: Optional[Mapping[str, str]] = None) -> str:
    """HELM-495: the route log readers should open: HELM_LOG, else DEFAULT_LOG_DIR/route.jsonl."""
    env = os.environ if environ is None else environ
    return (env.get("HELM_LOG") or "").strip() or os.path.join(DEFAULT_LOG_DIR, "route.jsonl")


def legacy_config_dir(environ: Optional[Mapping[str, str]] = None) -> str:
    """The legacy config directory from HELM_LEGACY_CONFIG_DIR, or "" (disabled) when unset/blank."""
    env = os.environ if environ is None else environ
    return (env.get(LEGACY_DIR_ENV) or "").strip().rstrip("/")


def resolve(env_var: str, filename: str, *,
            environ: Optional[Mapping[str, str]] = None,
            legacy_dir: Optional[str] = None,
            exists: Callable[[str], bool] = os.path.exists,
            warn: Callable[[str], None] | None = None) -> str:
    """Return the path HELM should read ``filename`` from (see module doc).

    Pure given ``environ``/``exists``; the only side effects are the legacy
    record and the one-line warning on a legacy hit. ``legacy_dir`` None means
    HELM_LEGACY_CONFIG_DIR from ``environ``; "" disables the legacy step.
    """
    env = os.environ if environ is None else environ
    if legacy_dir is None:
        legacy_dir = legacy_config_dir(env)
    new_path = os.path.join(config_dir(env), filename)
    explicit = (env.get(env_var) or "").strip()
    if explicit:
        # review 20261019 (FIX-NOW): an explicit env var that still points
        # into the legacy directory IS a legacy read. Record it, or /isolation's
        # config_legacy_paths == [] would claim "fully moved" on a 2.25 proxy
        # started under the old unit (HELM_CONF=<old-home>/helm.conf).
        if legacy_dir and _under(explicit, legacy_dir):
            _record_legacy(explicit, f"set explicitly via {env_var}", new_path, warn)
        return explicit
    if exists(new_path):
        return new_path
    if not legacy_dir:
        return new_path
    legacy_path = os.path.join(legacy_dir, filename)
    if exists(legacy_path):
        _record_legacy(legacy_path, f"new location {new_path} is missing", new_path, warn)
        return legacy_path
    # Neither exists: hand back the NEW path so a missing-file error names the
    # place the file is supposed to live, not the retired one.
    return new_path


def resolve_all(environ: Optional[Mapping[str, str]] = None, **kw) -> dict[str, str]:
    """Resolve every file in FILES. Keys are the env var names."""
    return {var: resolve(var, name, environ=environ, **kw) for var, name in FILES.items()}


def legacy_in_use() -> list[str]:
    """Legacy-directory paths this process resolved to (copy)."""
    return list(_legacy_hits)


def _reset_for_tests() -> None:
    _legacy_hits.clear()


def _under(path: str, directory: str) -> bool:
    """True if ``path`` is ``directory`` or lies inside it (lexical, no symlink resolution)."""
    d = directory.rstrip("/") or "/"
    p = os.path.normpath(path)
    return p == d or p.startswith(d + "/")


def _record_legacy(path: str, why: str, new_path: str,
                   warn: Callable[[str], None] | None) -> None:
    if path in _legacy_hits:
        return
    _legacy_hits.append(path)
    (warn or _default_warn)(
        f"[helm] DEPRECATED config path in use: {path} ({why}; "
        f"expected {new_path}; INFRA-464, fallback removed after 2.25)")


def _default_warn(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)
