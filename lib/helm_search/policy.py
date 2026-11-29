"""Caller policy (design s8, stage A). First failure refuses; order is the contract.

Deliberately NOT applied here (design s8.7): census ``cloud_policy`` (governs helm/cloud chat),
the HELM-148 P1/P2 cloud rule, the census ``never_cloud`` list. operator Q1 20261101: sovereignty-
blocked callers (the advisory agents/CRM/abliterated) MAY search (``respect_sovereignty_block`` false);
the memory floor and embedders stay closed regardless."""
from __future__ import annotations

from typing import Optional

from .contract import Refusal

NON_IDENTITIES = ("", "unknown", "legacy", "legacy-generate")   # = proxy _MINIMAX_NON_IDENTITIES


def check_flag(cfg, aids) -> Optional[Refusal]:
    """Step 1: flag + mode. ``guard_only`` is NOT a refusal here (the handler runs B and returns
    a verdict with no provider call)."""
    mode = cfg.effective_mode
    if mode == "off":
        return Refusal("A", "flag_off", "search is disabled (search.enabled/mode)")
    if mode == "canary" and not any(a in cfg.canary_agents for a in aids):
        return Refusal("A", "not_canary", "search is in canary; caller is not a canary agent")
    return None


def check_caller(ctx, aids, never_cloud_raw) -> Optional[Refusal]:
    """Steps 2-6."""
    if ctx.spark_only():
        return Refusal("A", "spark_only", "HELM is in Spark-only mode; no external call")
    if not ctx.gate_enabled():
        return Refusal("A", "panic_gate_closed", "outbound panic gate is closed")
    if ctx.isolation_mode() == "OFF":
        return Refusal("A", "isolation_off", "isolation mode OFF")
    ids = [a for a in aids if a.strip().lower() not in NON_IDENTITIES]
    if not ids:
        return Refusal("A", "no_agent_id", "a real agent_id (or X-HELM-Agent) is required")
    if any("embed" in a.lower() for a in ids):
        return Refusal("A", "embedder_caller", "embedding callers never reach a search provider")
    if any(ctx.is_memory_floor(a) for a in ids):
        return Refusal("A", "memory_floor", "memory-system callers never reach a search provider")
    if ctx.never_cloud_flag(never_cloud_raw):
        return Refusal("A", "never_cloud_request", "request carries never_cloud (or a malformed value)")
    if ctx.cfg.respect_sovereignty_block and any(ctx.is_sovereignty_blocked(a) for a in ids):
        return Refusal("A", "blocked_caller", "caller is sovereignty-blocked and search.respect_sovereignty_block is on")
    return None


def resolve_provider(ctx, name: str):
    """-> (provider, None) | (None, Refusal). Stubs refuse as provider_stub even if a config row
    claims enabled; only role 'primary' providers can serve a request."""
    prov = ctx.registry.get(name)
    if prov is None:
        return None, Refusal("C", "provider_unknown", "no such search provider")
    if getattr(prov, "stub", False):
        return None, Refusal("C", "provider_stub", "provider is a stub (no network code)")
    if not prov.enabled or prov.role != "primary":
        return None, Refusal("C", "provider_disabled", "provider is disabled or not a primary")
    if prov.configured() is not None:   # HELM-322 FIX-NOW-3: no key / no search_url -> refuse, zero I/O
        return None, Refusal("C", "provider_not_configured",
                             "provider has no key or search_url configured; the query did not leave the box")
    return prov, None
