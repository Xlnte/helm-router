"""Serper search provider - STUB (HELM-207 Q10; only used when the operator enables the serper provider in config).

Contains NO network code and imports NO HTTP client: `search()` raises ProviderDisabled before
any I/O, whatever the config says. A test asserts this module imports nothing but .base.
Replacing the stub is a deliberate ticket, not a config flip."""
from __future__ import annotations

from .base import ProviderDisabled, SearchProvider


class SerperProvider(SearchProvider):
    name = "serper"
    provider_class = "EXTERNAL_CLOUD"
    enabled = False
    role = "disabled"
    stub = True

    def search(self, q, *, n, lang=None, timeout_s=0.0):
        raise ProviderDisabled("provider_stub", "serper is a stub; no network code exists")
