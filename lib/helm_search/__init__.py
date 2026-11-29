"""HELM-207 search package. The proxy imports exactly ``handle`` and ``build_ctx``
(plus ``providers.minimax.parse_organic``, shared with the chat lane).

Pipeline (design s1): A caller policy -> request validation -> provider selection -> B0
deterministic rules -> B1/B2 model guards (SEAM, fail closed) -> C provider call -> D inbound
verification (SEAM; rows are tagged ``unverified`` until it lands) -> E response.
HELM-343: B1/B2 = ``guards.GuardRunner`` on ``ctx.guards`` when the proxy injects ``local_route``.
Flag default OFF: ``search.enabled`` false => 403 flag_off and ZERO provider calls."""
from __future__ import annotations

import time
from typing import Optional

from . import audit, contract as c, denylist, outbound, policy
from .ctx import COUNTERS, SearchContext, build_ctx  # noqa: F401  (build_ctx is the proxy's entry)
from .providers.base import ProviderDisabled
from .providers.minimax import DEFAULT_DISCLAIMER

__all__ = ["handle", "build_ctx", "COUNTERS"]


def _refuse(ctx, r: c.Refusal, rid: str, aid: str, q: Optional[str] = None, qsha: Optional[str] = None):
    ctx.counters.inc("search_refused_total", stage=r.stage, reason=r.reason)
    ctx.log_line({"event": "search_refused", "agent_id": aid, "stage": r.stage, "reason": r.reason,
                  "request_id": rid, "query_sha12": qsha})
    # HELM-343 D-3: guard_unavailable is an AVAILABILITY refusal (TESTING isolation, model down) with
    # zero tuning value; auditing it would write every canary query in plaintext. Not audited.
    if q is not None and r.stage in ("B0", "B1", "B2") and r.reason != "guard_unavailable":
        audit.write_refusal(ctx, agent_id=aid, stage=r.stage, reason=r.reason, q=q, request_id=rid,
                            spans=r.spans)
    return 403, c.refusal_body(r, rid, qsha)


def handle(ctx: Optional[SearchContext], body, headers=None):
    """-> (http_status, body_dict). Never raises."""
    rid = c.new_request_id()
    try:
        if ctx is None:
            # HELM-322 FIX-NOW-2: counted on the module COUNTERS. Not logged: without a ctx there is
            # no log_line to reach (the proxy logs its own reload failure that left ctx None).
            COUNTERS.inc("search_unavailable_total")
            return 503, {"ok": False, "error": "search_unavailable", "error_id": c.E_UNAVAILABLE,
                         "request_id": rid}
        return _handle(ctx, body, rid)
    except Exception as exc:  # noqa: BLE001 - absorb at the boundary that can report (five-point rule)
        if ctx is not None:
            ctx.counters.inc("search_internal_error_total")
            ctx.log_line({"event": "search_internal_error", "request_id": rid,
                          "error": f"{type(exc).__name__}: {exc}"})
        return 500, {"ok": False, "error": "search_internal", "error_id": c.E_INTERNAL, "request_id": rid}


def _handle(ctx: SearchContext, body, rid: str):
    t0 = time.monotonic()
    cfg = ctx.cfg
    if not isinstance(body, dict):
        return 400, c.bad_request_body("body", rid)
    aids = c.caller_ids(body)
    aid = aids[0] if aids else ""
    r = policy.check_flag(cfg, aids)                      # A1
    if r:
        return _refuse(ctx, r, rid, aid)
    req, bad = c.parse_request(body, cfg, aid)            # validation (400)
    if bad:
        ctx.counters.inc("search_badreq_total", field=bad)
        return 400, c.bad_request_body(bad, rid)
    qsha = c.q_sha12(req.q)
    r = policy.check_caller(ctx, aids, req.never_cloud_raw)   # A2-A6
    if r:
        return _refuse(ctx, r, rid, aid, qsha=qsha)
    prov, r = policy.resolve_provider(ctx, req.provider)
    if r:
        return _refuse(ctx, r, rid, aid, qsha=qsha)
    prio = _priority(ctx, aid, req.priority)
    ctx.counters.inc("search_requests_total", provider=prov.name)
    ctx.log_line({"event": "search_request", "request_id": rid, "agent_id": aid, "priority": prio,
                  "provider": prov.name, "n": req.n, "verify": req.verify, "query_sha12": qsha,
                  "query_chars": len(req.q), "lang": req.lang})   # lang logged, NOT forwarded (HELM-322 D7)

    # ---- B0 (HELM-342)
    gcfg = cfg.guard
    path = str(gcfg.get("denylist_file") or "")
    digests = denylist.load(path) if path else None
    if digests is None:
        ctx.counters.inc("search_denylist_missing_total")
    req.denylist_present = digests is not None
    r = outbound.check_b0(req.q, max_chars=gcfg["max_query_chars"], max_words=gcfg["max_query_words"],
                          census=outbound.census_tokens(ctx.priorities()), digests=digests,
                          tenant_tokens=gcfg.get("tenant_tokens") or ())
    if r:
        return _refuse(ctx, r, rid, aid, q=req.q, qsha=qsha)
    # ---- B1/B2 (SEAM). guard_only measures B0 alone while the guards are unbuilt.
    if cfg.effective_mode == "guard_only":
        r = outbound.run_model_guards(ctx, req, rid) if ctx.guards is not None else None
        if r:
            return _refuse(ctx, r, rid, aid, q=req.q, qsha=qsha)
        stages = ["B0"] + (["B1", "B2"] if ctx.guards is not None else [])
        return 200, {"ok": True, "guard_only": True, "request_id": rid, "query_sha12": qsha,
                     "verdict": {"passed": True, "stages": stages, "complete": ctx.guards is not None,
                                 "kind": req.guard_kind}}
    r = outbound.run_model_guards(ctx, req, rid)
    if r:
        return _refuse(ctx, r, rid, aid, q=req.q, qsha=qsha)
    if time.monotonic() - t0 > cfg.deadline_s:
        return _timeout(ctx, "outbound", rid, aid, qsha)

    # ---- C provider call (cloud room shared with the chat lane, the operator/design Q8)
    room = f"cloud:{prov.name}"
    t_wr = time.monotonic()
    alive = ctx.client_alive()
    admitted = ctx.cloud_wr.admit(room, prio, alive=alive)
    wr_ms = int((time.monotonic() - t_wr) * 1000)
    if admitted is None:
        return 499, ctx.client_gone_body("cloud_waiting_room", wr_ms, aid, prio, backend=prov.name)
    try:
        remaining = max(1.0, cfg.deadline_s - (time.monotonic() - t0))
        pr = prov.search(req.q, n=req.n, lang=req.lang, timeout_s=remaining)
    except ProviderDisabled as exc:   # defence in depth: resolve_provider already refuses stubs
        return _refuse(ctx, c.Refusal("C", exc.reason if exc.reason in c.REASONS else "provider_disabled",
                                      "provider refused before any I/O"), rid, aid, qsha=qsha)
    finally:
        ctx.cloud_wr.release(room)
    ctx.log_line({"event": "search_provider_call", "request_id": rid, "agent_id": aid, "provider": prov.name,
                  "status": pr.status, "results": len(pr.results), "raw_count": pr.raw_count,   # HELM-322 D4
                  "upstream_status": pr.upstream_status, "latency_ms": pr.latency_ms,
                  "cwr_wait_ms": wr_ms, "region": prov.region, "query_sha12": qsha,
                  **({"error": pr.error} if pr.error else {})})
    if pr.status == "rate_limited":   # HELM-322 D5: quota spent upstream. No HELM retry, no sleep.
        ctx.counters.inc("search_rate_limited_total", provider=prov.name)
        return 429, c.rate_limited_body(prov.name, pr.retry_after_s, rid, qsha)
    if pr.status in ("error", "unreachable"):
        ctx.counters.inc("search_failed_total", provider=prov.name)
        return 502, c.failed_body(prov.name, pr.upstream_status, pr.error or "provider_error", rid, qsha)
    if time.monotonic() - t0 > cfg.deadline_s:
        return _timeout(ctx, "provider", rid, aid, qsha)

    # ---- D inbound verification (SEAM). Never untagged: without it every row is `unverified`.
    rows = [x.public() for x in pr.results]
    if req.verify == "outbound_only":   # HELM-322 D3: the caller verifies every URL itself
        inbound = {"status": "skipped_by_caller"}
        tagged = [dict(r_, tag="unverified", corroborated_by=[], judge_note=None) for r_ in rows]
    elif ctx.inbound is not None:
        tagged, inbound = ctx.inbound(ctx, req, pr.results)
    else:
        inbound = {"status": "not_built"}
        tagged = [dict(r_, tag="unverified", corroborated_by=[], judge_note=None) for r_ in rows]
    counts = {t: sum(1 for x in tagged if x.get("tag") == t) for t in c.TAGS}
    for t, n_ in counts.items():
        if n_:
            ctx.counters.inc("search_results_tagged_total", n_, tag=t)
    inbound = {**inbound, "counts": counts}
    return 200, {
        "ok": True, "request_id": rid, "provider": prov.name, "provider_class": prov.provider_class,
        "region": prov.region, "query_sha12": qsha, "query_chars": len(req.q),
        "search_status": pr.status, "results": tagged, "raw_count": pr.raw_count,
        "provider_hints_applied": [],   # HELM-322 D7: lang is accepted + logged, never forwarded in v1
        "verification": {"outbound": {"passed": True, "stages": ["B0", "B1", "B2"], "kind": req.guard_kind},
                         "inbound": inbound},
        "disclaimer": getattr(prov, "disclaimer", DEFAULT_DISCLAIMER),
        "latency_ms": int((time.monotonic() - t0) * 1000)}


def _timeout(ctx, stage: str, rid: str, aid: str, qsha):
    """504 at ``stage`` (outbound | provider): counted AND logged (HELM-322 FIX-NOW-2)."""
    ctx.counters.inc("search_timeout_total", stage=stage)
    ctx.log_line({"event": "search_timeout", "stage": stage, "request_id": rid, "agent_id": aid,
                  "query_sha12": qsha})
    return 504, c.timeout_body(stage, rid, qsha)


def _priority(ctx, aid: str, explicit) -> int:
    try:
        return int(ctx.resolve_priority(aid, explicit))
    except Exception as exc:  # noqa: BLE001 - priority is advisory; log and use the lowest-urgency default
        ctx.log_line({"event": "search_priority_error", "error": f"{type(exc).__name__}: {exc}"})
        return 6
