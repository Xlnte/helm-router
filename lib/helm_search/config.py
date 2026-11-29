"""``search:`` block of helm-routes.yaml -> SearchConfig. Fails CLOSED: any invalid value that
matters for safety disables search and is reported in ``errors`` (logged by the ctx builder)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .. import config_paths

MODES = ("off", "guard_only", "canary", "open")
_GUARD_DEFAULTS = {"model_a": "helm/small", "model_b": "helm/large", "priority_cap": 3, "timeout_s": 4,
                   "verdict_cache_ttl_s": 3600, "verdict_cache_max": 2048, "max_query_chars": 300,
                   "max_query_words": 32,
                   # HELM-343 FILE-3: was <secrets-dir>/... (0700 <operator>; helm-proxy runs as <service-user>, so
                   # B0 rule 7 was skipped invisibly). The config dir is readable by <service-user>.
                   # HELM-494 L2: "denylist_file" is filled by _guard_defaults() from HELM_CONFIG_DIR.
                   # lower-case host / tailnet / address fragments B0 refuses as tenant tokens (operator-specific)
                   "tenant_tokens": []}
_VERIFY_DEFAULTS = {"crosscheck": "searxng", "judge_model": "helm/small", "judge_timeout_s": 5,
                    "title_jaccard_min": 0.5}
_AUDIT_DEFAULTS = {"retention_days": 14}   # HELM-494 L2: "plaintext_file" is filled by _audit_defaults() beside HELM_LOG


def _guard_defaults() -> dict:
    """Guard defaults with the denylist path under the CURRENT HELM_CONFIG_DIR (read per call, not at import)."""
    return {**_GUARD_DEFAULTS,
            "denylist_file": os.path.join(config_paths.config_dir(), "helm-search-denylist.sha256")}


def _audit_defaults() -> dict:
    """Audit defaults with the refused-query file beside the CURRENT HELM_LOG."""
    return {**_AUDIT_DEFAULTS, "plaintext_file": os.path.join(config_paths.log_dir(), "search-refused.jsonl")}


@dataclass(frozen=True)
class SearchConfig:
    enabled: bool = False
    mode: str = "off"
    canary_agents: tuple = ()
    default_provider: str = "minimax"
    n_default: int = 8
    n_max: int = 10
    deadline_s: float = 40.0
    providers: dict = field(default_factory=dict)
    guard: dict = field(default_factory=_guard_defaults)
    verify: dict = field(default_factory=lambda: dict(_VERIFY_DEFAULTS))
    refused_audit: dict = field(default_factory=_audit_defaults)
    respect_sovereignty_block: bool = False   # operator Q1 20261101: search is open to blocked callers
    errors: tuple = ()

    @property
    def effective_mode(self) -> str:
        return self.mode if self.enabled else "off"


def _int(v, default, lo=1, hi=10**9):
    try:
        i = int(v)
    except (TypeError, ValueError):
        return default
    return i if lo <= i <= hi else default


def _merge(raw, defaults):
    out = dict(defaults)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if v is not None})
    return out


def _audit_cfg(raw) -> dict:
    """HELM-343 FILE-4: an EXPLICIT ``plaintext_file: null`` (or ``false``/``""``) DISABLES the refused-query
    audit. ``_merge`` drops None values (so null used to fall back to the default path); this key is the one
    place where null must mean "off", not "default"."""
    out = _merge(raw, _audit_defaults())
    if isinstance(raw, dict) and "plaintext_file" in raw and raw["plaintext_file"] in (None, False, ""):
        out["plaintext_file"] = ""
    return out


def parse_search_config(raw) -> SearchConfig:
    if raw is None:
        return SearchConfig()
    errors = []
    if not isinstance(raw, dict):
        return SearchConfig(errors=("search block is not a mapping",))
    enabled = raw.get("enabled") is True
    mode = str(raw.get("mode") or "off").strip().lower()
    if mode not in MODES:
        errors.append(f"unknown mode {mode!r}; forced off")
        mode, enabled = "off", False
    guard = _merge(raw.get("guard"), _guard_defaults())
    tt = guard.get("tenant_tokens")
    if tt is not None and not isinstance(tt, (list, tuple)):
        errors.append("guard.tenant_tokens is not a list; ignored")
    guard["tenant_tokens"] = [str(t).strip().lower() for t in tt if str(t).strip()] if isinstance(tt, (list, tuple)) else []
    guard["priority_cap"] = _int(guard["priority_cap"], 3, 1, 7)
    guard["max_query_chars"] = _int(guard["max_query_chars"], 300, 1, 2000)
    guard["max_query_words"] = _int(guard["max_query_words"], 32, 1, 200)
    guard["verdict_cache_ttl_s"] = _int(guard["verdict_cache_ttl_s"], 3600, 1, 86400)
    guard["verdict_cache_max"] = _int(guard["verdict_cache_max"], 2048, 1, 100000)
    try:   # HELM-343: per-guard-call deadline handed to HELM (bounds the wait AND the model call)
        to = float(guard["timeout_s"])
        if not 1.0 <= to <= 120.0:
            raise ValueError(to)
        guard["timeout_s"] = to
    except (TypeError, ValueError):
        errors.append(f"guard.timeout_s {guard['timeout_s']!r} not in 1..120; default 4 used")
        guard["timeout_s"] = 4.0
    # HELM-343 FILE-H (3.4.2): /route IGNORES literal model names by contract (HELM-14: classification falls back
    # to task_type or "drafting"; verified live 20261101: a literal model_a silently ran B1 on LOCAL_MID). Only
    # helm/* semantic names steer a guard, so anything else is refused loudly and search is forced off.
    for gk in ("model_a", "model_b"):
        if not str(guard[gk]).strip().startswith("helm/"):
            errors.append(f"guard.{gk} {guard[gk]!r} must be a helm/* semantic name (literal model names are "
                          "ignored by /route); search forced off")
            enabled = False
    if str(guard["model_a"]).strip() == str(guard["model_b"]).strip():
        errors.append("guard.model_a == guard.model_b (B2 must be a different model); search forced off")
        enabled = False
    provs = raw.get("providers")
    provs = {str(k): dict(v) for k, v in provs.items() if isinstance(v, dict)} if isinstance(provs, dict) else {}
    for pname, prow in provs.items():   # HELM-322 D7: extra_fields must be a mapping (default {})
        ef = prow.get("extra_fields")
        if ef is not None and not isinstance(ef, dict):
            errors.append(f"providers.{pname}.extra_fields is not a mapping; ignored")
            prow["extra_fields"] = {}
    canary = raw.get("canary_agents")
    canary = tuple(str(a) for a in canary) if isinstance(canary, (list, tuple)) else ()
    n_max = _int(raw.get("n_max"), 10, 1, 50)
    try:
        deadline = float(raw.get("deadline_s", 40))
        deadline = deadline if deadline > 0 else 40.0
    except (TypeError, ValueError):
        deadline = 40.0
    return SearchConfig(
        enabled=enabled, mode=mode, canary_agents=canary,
        default_provider=str(raw.get("default_provider") or "minimax"),
        n_default=min(_int(raw.get("n_default"), 8, 1, 50), n_max), n_max=n_max, deadline_s=deadline,
        providers=provs, guard=guard, verify=_merge(raw.get("verify"), _VERIFY_DEFAULTS),
        refused_audit=_audit_cfg(raw.get("refused_audit")),
        respect_sovereignty_block=raw.get("respect_sovereignty_block") is True, errors=tuple(errors))
