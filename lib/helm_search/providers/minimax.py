"""MiniMax M3 search provider (api.minimax.cn ``coding_plan/search``, organic[]).

``parse_organic`` is THE organic[] parser: ``helm-proxy-v2.py::_call_minimax`` (chat lane)
and this provider both call it - one parser, one shape test (design s2, s13)."""
from __future__ import annotations

import os
import time
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

from .base import ProviderResponse, SearchProvider, SearchResult

DEFAULT_DISCLAIMER = ("Answered by MiniMax M3 via minimax.cn (China API): answers follow China's rules; "
                      "some political questions get no answer; may be China-centric.")


def parse_organic(organic, limit: int) -> list:
    """organic[] -> list of {title, link, snippet, date} dicts, same field caps the chat lane
    always used (200/300/500/40), first ``limit`` dict items only. Non-list -> []."""
    out = []
    if not isinstance(organic, list):
        return out
    for item in organic[:max(0, int(limit))]:
        if isinstance(item, dict):
            out.append({"title": str(item.get("title") or "")[:200],
                        "link": str(item.get("link") or "")[:300],
                        "snippet": str(item.get("snippet") or "")[:500],
                        "date": str(item.get("date") or "")[:40]})
    return out


def retry_after_s(headers) -> Optional[float]:
    """Upstream ``Retry-After`` (delta-seconds or HTTP-date) -> seconds >= 0, else None.
    Header lookup is case-insensitive; anything unparseable is None (never a guess)."""
    if not headers:
        return None
    try:
        items = headers.items()
    except AttributeError:
        return None
    raw = next((str(v).strip() for k, v in items if str(k).lower() == "retry-after"), "")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None or when.tzinfo is None:
        return None
    return max(0.0, round(when.timestamp() - time.time(), 1))


class MiniMaxProvider(SearchProvider):
    name = "minimax"
    region = "CN"
    provider_class = "EXTERNAL_CLOUD_CN"

    def __init__(self, cfg: dict, post: Callable, *, role: str = "primary", enabled: bool = True,
                 getenv: Callable = os.environ.get, extra_fields=None):
        self._cfg = cfg if isinstance(cfg, dict) else {}   # cloud_providers.minimax (reused, not copied)
        self._post = post                                    # proxy _json_post_bearer
        self._getenv = getenv
        self.role = role
        self.enabled = bool(enabled)
        self.region = str(self._cfg.get("region") or "CN")
        self.disclaimer = str(self._cfg.get("disclaimer") or DEFAULT_DISCLAIMER)
        # HELM-322 D7: canary-day experiment seam. Static upstream body fields from
        # search.providers.minimax.extra_fields (default {}); ``q`` can never be overridden.
        ef = extra_fields if isinstance(extra_fields, dict) else {}
        self.extra_fields = {str(k): v for k, v in ef.items() if str(k) != "q"}

    @property
    def timeout_s(self) -> float:
        try:
            v = float(self._cfg.get("search_timeout_s"))
            return v if v > 0 else 15.0
        except (TypeError, ValueError):
            return 15.0

    def configured(self) -> Optional[str]:
        """None when callable; else the reason it is not."""
        if not str(self._cfg.get("search_url") or ""):
            return "search_url_missing"
        if not str(self._getenv(str(self._cfg.get("key_env") or ""), "") or "").strip():
            return "provider_key_missing"
        return None

    def search(self, q, *, n, lang=None, timeout_s=15.0) -> ProviderResponse:
        miss = self.configured()
        if miss:
            return ProviderResponse(status="error", error=miss)
        key = str(self._getenv(str(self._cfg["key_env"]), "")).strip()
        t0 = time.monotonic()
        status, body, headers, err, ok = self._post(
            str(self._cfg["search_url"]), key, {**self.extra_fields, "q": q}, min(float(timeout_s), self.timeout_s) if timeout_s else self.timeout_s,
            unreachable_label="minimax_search_unreachable")
        ms = int((time.monotonic() - t0) * 1000)
        if status == 429:   # HELM-322 D5: quota spent upstream; a first-class shape, never a retry loop
            return ProviderResponse(status="rate_limited", latency_ms=ms, error=str(err or "rate_limited")[:200],
                                    upstream_status=429, retry_after_s=retry_after_s(headers))
        organic = body.get("organic") if isinstance(body, dict) else None
        if not (ok and isinstance(organic, list)):
            text = str(err or "no_organic")[:200]
            kind = "unreachable" if "minimax_search_unreachable" in str(body) or status == 502 else "error"
            return ProviderResponse(status=kind, latency_ms=ms, error=text, upstream_status=status)
        rows = parse_organic(organic, n)
        res = [SearchResult(title=r["title"], link=r["link"], snippet=r["snippet"], date=r["date"] or None,
                            source_engine="minimax", rank=i + 1, region=self.region)
               for i, r in enumerate(rows)]
        return ProviderResponse(results=res, status="ok" if res else "ok_empty", latency_ms=ms,
                                raw_count=len(organic), upstream_status=status)
