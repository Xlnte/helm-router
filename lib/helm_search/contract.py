"""POST /v1/search request parse + every response shape (design s4). Error ids and refusal
reasons are CLOSED sets: a refusal reason not in REASONS is a programming error (asserted in
tests), so a dashboard can enumerate them."""
from __future__ import annotations

import hashlib
import re
import time
import uuid
from dataclasses import dataclass
from typing import Optional

E_REFUSED = "HELM-SEARCH-REFUSED"
E_UPSTREAM = "HELM-SEARCH-UPSTREAM"
E_TIMEOUT = "HELM-SEARCH-TIMEOUT"
E_BADREQ = "HELM-SEARCH-BADREQ"
E_UNAVAILABLE = "HELM-SEARCH-UNAVAILABLE"   # package/ctx not loaded
E_INTERNAL = "HELM-SEARCH-INTERNAL"          # handler bug, shaped, logged, counted
E_RATE_LIMITED = "HELM-SEARCH-RATE-LIMITED"  # HELM-322: provider quota spent (upstream 429); nothing failed

REASONS = frozenset((
    "flag_off", "mode_guard_only", "not_canary", "panic_gate_closed", "isolation_off", "spark_only",
    "no_agent_id", "memory_floor", "embedder_caller", "never_cloud_request", "blocked_caller",
    "provider_disabled", "provider_stub", "provider_unknown", "q_too_long", "q_shape", "secret_pattern",
    "pii_pattern", "tenant_token", "private_name", "not_a_search", "guard_unparseable", "guard_unsafe",
    "adversarial_leak_possible", "guard_unavailable",
    "provider_not_configured"))   # HELM-322 FIX-NOW-3: no key/search_url -> the query did not leave the box

VERIFY_MODES = ("full", "outbound_only")
TAGS = ("confirmed", "disputed", "unverified")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$")


@dataclass(frozen=True)
class Refusal:
    stage: str      # "A" policy | "B0" | "B1" | "B2" | "C" provider selection
    reason: str
    detail: str     # fixed text per reason; NEVER contains the query
    # HELM-322 FIX-NOW-1: (start, end) character spans of q that matched a secret/PII rule, so the
    # refused-query audit can mask them. Empty for every other reason.
    spans: tuple = ()


@dataclass
class SearchRequest:
    q: str
    agent_id: str
    priority: Optional[int]
    provider: str
    n: int
    lang: Optional[str]
    verify: str
    never_cloud_raw: object
    task_id: Optional[str]
    # HELM-343: set by the handler / GuardRunner (never by the caller's body)
    denylist_present: bool = False     # B0 rule 7 ran (B1/B2 prompts are told when it did not)
    guard_kind: Optional[str] = None   # B1 ``kind`` (s6), returned under verification.outbound


def new_request_id() -> str:
    return "srch-" + time.strftime("%Y%m%d", time.gmtime()) + "-" + uuid.uuid4().hex[:10]


def q_sha12(q: str) -> str:
    return hashlib.sha256(q.encode("utf-8")).hexdigest()[:12]


def caller_ids(body: dict) -> list:
    """Identities a request carries (agent_id, then user), like the chat lane."""
    out = []
    for k in ("agent_id", "user"):
        v = body.get(k)
        s = str(v).strip() if v is not None else ""
        if s and s not in out:
            out.append(s)
    return out


def parse_request(body: dict, cfg, aid: str):
    """-> (SearchRequest, None) | (None, bad_field). q is validated for TYPE and emptiness only;
    length/shape is a B0 refusal (q_too_long / q_shape), not a 400."""
    q = body.get("q")
    if not isinstance(q, str) or not q.strip():
        return None, "q"
    n = body.get("n", cfg.n_default)
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= cfg.n_max:
        return None, "n"
    provider = body.get("provider", "auto")
    if not isinstance(provider, str) or not _ID_RE.match(provider):
        return None, "provider"
    verify = body.get("verify", "full")
    if verify not in VERIFY_MODES:
        return None, "verify"
    lang = body.get("lang")
    if lang is not None and not (isinstance(lang, str) and re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?", lang)):
        return None, "lang"
    prio = body.get("priority")
    if prio is not None and (isinstance(prio, bool) or not isinstance(prio, int) or not 1 <= prio <= 7):
        return None, "priority"
    tid = body.get("task_id")
    if tid is not None and not (isinstance(tid, str) and _ID_RE.match(tid)):
        return None, "task_id"
    return SearchRequest(q=q.strip(), agent_id=aid, priority=prio,
                         provider=cfg.default_provider if provider == "auto" else provider,
                         n=n, lang=lang, verify=verify, never_cloud_raw=body.get("never_cloud"),
                         task_id=tid), None


def refusal_body(r: Refusal, request_id: str, qsha: Optional[str] = None) -> dict:
    assert r.reason in REASONS, r.reason
    b = {"ok": False, "error": "search_refused", "stage": r.stage, "reason": r.reason,
         "error_id": E_REFUSED, "detail": r.detail, "request_id": request_id}
    if qsha:
        b["query_sha12"] = qsha
    return b


def bad_request_body(field_name: str, request_id: str) -> dict:
    return {"ok": False, "error": "bad_request", "error_id": E_BADREQ, "field": field_name,
            "request_id": request_id}


def failed_body(provider: str, upstream_status, detail: str, request_id: str, qsha: str) -> dict:
    return {"ok": False, "error": "search_failed", "error_id": E_UPSTREAM, "provider": provider,
            "upstream_status": upstream_status, "detail": str(detail)[:200], "request_id": request_id,
            "query_sha12": qsha}


def rate_limited_body(provider: str, retry_after_s, request_id: str, qsha: Optional[str]) -> dict:
    """HELM-322 D5: the provider refused for quota (upstream 429). HELM does NOT retry or sleep;
    ``retry_after_s`` is the upstream Retry-After when it sent one, else None. The caller decides."""
    b = {"ok": False, "error": "search_rate_limited", "error_id": E_RATE_LIMITED, "provider": provider,
         "upstream_status": 429, "retry_after_s": retry_after_s, "request_id": request_id}
    if qsha:
        b["query_sha12"] = qsha
    return b


def timeout_body(stage: str, request_id: str, qsha: Optional[str]) -> dict:
    b = {"ok": False, "error": "search_timeout", "error_id": E_TIMEOUT, "stage": stage,
         "request_id": request_id}
    if qsha:
        b["query_sha12"] = qsha
    return b
