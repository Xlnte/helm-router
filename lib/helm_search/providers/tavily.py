"""Tavily search provider - STUB (HELM-207 Q10; HELM-135 future option).

Contains NO network code and imports NO HTTP client: `search()` raises ProviderDisabled before
any I/O, whatever the config says. A test asserts this module imports nothing but .base.
Replacing the stub is a deliberate ticket, not a config flip."""
from __future__ import annotations

from .base import ProviderDisabled, SearchProvider


class TavilyProvider(SearchProvider):
    name = "tavily"
    provider_class = "EXTERNAL_CLOUD"
    enabled = False
    role = "disabled"
    stub = True

    def search(self, q, *, n, lang=None, timeout_s=0.0):
        raise ProviderDisabled("provider_stub", "tavily is a stub; no network code exists")
