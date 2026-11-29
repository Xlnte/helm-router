"""HELM-207 / HELM-340: search provider interface. No network code lives in this package:
HTTP is performed by an injected callable (the proxy's ``_json_post_bearer``), so a provider
that is a stub CANNOT reach the network - there is nothing to reach it with."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal, Optional


class ProviderDisabled(Exception):
    """Raised BEFORE any I/O by a disabled / stub provider. ``reason`` is a closed refusal
    reason (``provider_disabled`` | ``provider_stub``)."""

    def __init__(self, reason: str = "provider_disabled", detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class ProviderError(Exception):
    """Programming/config error inside a provider (never an upstream failure: those are shaped)."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    link: str
    snippet: str
    date: Optional[str]
    source_engine: str            # "minimax" | "searxng:<engine>" | "serper" ...
    rank: int
    region: Optional[str]         # provider region, e.g. "CN"
    canonical: Optional[str] = None   # SEAM (inbound ticket): url_canon.canonicalize(link)

    def public(self) -> dict:
        return {"rank": self.rank, "title": self.title, "link": self.link, "snippet": self.snippet,
                "date": self.date, "source_engine": self.source_engine}


@dataclass
class ProviderResponse:
    results: list = field(default_factory=list)
    status: Literal["ok", "ok_empty", "error", "unreachable", "rate_limited"] = "error"
    latency_ms: int = 0
    error: Optional[str] = None
    raw_count: int = 0
    upstream_status: Optional[int] = None
    retry_after_s: Optional[float] = None   # HELM-322: upstream Retry-After on a 429, when sent


class SearchProvider(ABC):
    name: str = ""
    region: Optional[str] = None
    provider_class: str = ""      # "EXTERNAL_CLOUD_CN" | "LOCAL_METASEARCH" | ...
    enabled: bool = False
    role: Literal["primary", "crosscheck", "disabled"] = "disabled"
    stub: bool = False

    def configured(self) -> Optional[str]:
        """None when the provider can be called; else a short reason (e.g. key missing).
        HELM-322 FIX-NOW-3: policy refuses ``provider_not_configured`` BEFORE any call."""
        return None

    @abstractmethod
    def search(self, q: str, *, n: int, lang: Optional[str], timeout_s: float) -> ProviderResponse:
        """MUST NOT raise for upstream failures (shape them); MAY raise ProviderDisabled
        before any I/O."""
