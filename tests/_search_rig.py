"""Shared fakes for the HELM-207 search tests (no network; json_post_bearer is a recording fake)."""
from __future__ import annotations

import os  # noqa: F401
from pathlib import Path

import pytest  # noqa: F401

from lib.helm_search import build_ctx, handle

FAKE_NAMES = ("Zelda Fakename", "Orion Testperson")   # synthetic; the real denylist is CRM-produced
ROOT = Path(__file__).resolve().parent.parent

PRIORITIES = {"_default": 6, "map": {"example-chat": 3, "tenant-app": 4}, "cloud_policy": {"tenant-app": "never"},
              "never_cloud": ["example-chat-gateway"], "memory_roster": ["example-memory-chain", "example-memory"]}
MM = {"base_url": "https://api.minimax.cn/v1", "key_env": "TEST_MM_KEY", "region": "CN", "search_results": 5,
      "search_url": "https://api.minimax.cn/v1/coding_plan/search", "search_timeout_s": 15,
      "disclaimer": "Answered by MiniMax M3 via minimax.cn (China API)."}


def _search_cfg(**over):
    cfg = {"enabled": True, "mode": "open", "canary_agents": ["helm-search-canary"], "default_provider": "minimax",
           "providers": {"minimax": {"enabled": True, "role": "primary", "from": "cloud_providers.minimax"},
                         "searxng": {"enabled": True, "role": "crosscheck"},
                         "serper": {"enabled": True, "role": "primary", "stub": True},
                         "tavily": {"enabled": False, "role": "disabled", "stub": True}},
           "guard": {"denylist_file": "", "tenant_tokens": ["example-host", "example-tailnet", "10.0.0."]}, "refused_audit": {"plaintext_file": ""}}
    cfg.update(over)
    return cfg


class FakeWR:
    def __init__(self):
        self.admits, self.releases, self.result = [], [], True

    def admit(self, room, prio, alive=None):
        self.admits.append((room, prio))
        return self.result

    def release(self, room):
        self.releases.append(room)


class Rig:
    """A ctx wired to fakes; ``posts`` records every would-be provider call."""

    def __init__(self, monkeypatch, search=None, organic=None, **flags):
        monkeypatch.setenv("TEST_MM_KEY", "sk-test-never-logged")
        self.posts, self.events = [], []
        self.flags = {"spark_only": False, "gate": True, "isolation": "TRAFFIC", **flags}
        self.wr = FakeWR()
        self.organic = organic if organic is not None else [
            {"title": "T1", "link": "https://a.example/1", "snippet": "s1", "date": "2026-10-30"},
            {"title": "T2", "link": "https://b.example/2", "snippet": "s2", "date": ""}]
        self.post_result, self.post_delay = None, 0.0
        routes = {"cloud_providers": {"minimax": dict(MM)}, "search": search if search is not None else _search_cfg()}
        self.routes = routes

        def post(url, key, body, timeout_s, unreachable_label="x"):
            self.posts.append({"url": url, "body": body, "timeout": timeout_s})
            if self.post_delay:
                import time as _t
                _t.sleep(self.post_delay)
            if self.post_result is not None:
                return self.post_result
            return 200, {"organic": self.organic}, {}, None, True

        self.ctx = build_ctx(
            routes=lambda: self.routes, priorities=lambda: PRIORITIES, log_line=lambda e: self.events.append(dict(e)),
            spark_only=lambda: self.flags["spark_only"], gate_enabled=lambda: self.flags["gate"],
            isolation_mode=lambda: self.flags["isolation"],
            is_memory_floor=lambda a: any(t in a.lower() for t in ("example-memory", "example-memory-index", "example-memory-augment", "embed")),
            is_sovereignty_blocked=lambda a: a.lower().startswith(("vp-", "example-cabinet", "crm")),
            never_cloud_flag=lambda v: False if v in (None, False) else True,
            resolve_priority=lambda a, e: e if e is not None else 4, cloud_wr=self.wr,
            client_alive=lambda: None, client_gone_body=lambda *a, **k: {"error": "CLIENT_GONE"}, json_post_bearer=post)

    def call(self, body, guards=True):
        self.ctx.guards = (lambda ctx, req, rid: None) if guards else None   # SEAM stand-in: B1/B2 pass
        return handle(self.ctx, body)


def _b(q="latest NVIDIA DGX Spark firmware release", **kw):
    b = {"q": q, "agent_id": "example-jobs-x", "priority": 4}
    b.update(kw)
    return b




@pytest.fixture
def rig(monkeypatch):
    return Rig(monkeypatch)
