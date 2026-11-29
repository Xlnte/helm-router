"""name -> SearchProvider, built from ``search.providers`` (+ ``cloud_providers`` for MiniMax).

Adding a provider = one file implementing SearchProvider + one entry in KNOWN + one YAML row.
``searxng`` is a declared SEAM (cross-check source, later ticket): configured rows for it are
reported in ``skipped`` rather than silently ignored."""
from __future__ import annotations

from dataclasses import dataclass, field

from .providers.minimax import MiniMaxProvider
from .providers.serper import SerperProvider
from .providers.tavily import TavilyProvider

PENDING = ("searxng",)   # SEAM: inbound/cross-check ticket


@dataclass
class Registry:
    providers: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)   # name -> reason (visible, never silent)

    def get(self, name: str):
        return self.providers.get(name)


def build_registry(search_cfg, routes: dict, post, getenv) -> Registry:
    reg = Registry()
    rows = search_cfg.providers or {}
    for name, row in rows.items():
        if name in PENDING:
            reg.skipped[name] = "not_built"
        elif name == "minimax":
            src = str(row.get("from") or "cloud_providers.minimax").rpartition(".")[2]
            cfg = ((routes or {}).get("cloud_providers") or {}).get(src)
            if not isinstance(cfg, dict):
                reg.skipped[name] = f"cloud_providers.{src} missing"
                continue
            reg.providers[name] = MiniMaxProvider(cfg, post, role=str(row.get("role") or "primary"),
                                                  enabled=row.get("enabled") is True, getenv=getenv,
                                                  extra_fields=row.get("extra_fields"))
        elif name == "serper":
            reg.providers[name] = SerperProvider()
        elif name == "tavily":
            reg.providers[name] = TavilyProvider()
        else:
            reg.skipped[name] = "unknown_provider"
    return reg
