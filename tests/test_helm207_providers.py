"""HELM-340: lib/helm_search skeleton - config, provider ABC/registry, minimax provider, stubs."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from lib.helm_search.config import parse_search_config
from lib.helm_search.providers.base import ProviderDisabled
from lib.helm_search.providers.minimax import MiniMaxProvider, parse_organic
from lib.helm_search.providers.serper import SerperProvider
from lib.helm_search.providers.tavily import TavilyProvider


def test_config_guard_models_must_differ():
    cfg = parse_search_config({"enabled": True, "mode": "open", "guard": {"model_a": "helm/small", "model_b": "helm/small"}})
    assert cfg.enabled is False and cfg.effective_mode == "off" and cfg.errors


def test_config_tenant_tokens_not_a_list_is_reported():
    cfg = parse_search_config({"enabled": True, "mode": "open", "guard": {"tenant_tokens": "my-host"}})
    assert cfg.guard["tenant_tokens"] == []
    assert "guard.tenant_tokens is not a list; ignored" in cfg.errors


def test_config_bad_mode_fails_closed():
    cfg = parse_search_config({"enabled": True, "mode": "yolo"})
    assert cfg.effective_mode == "off" and cfg.errors


def test_shipped_example_has_search_block_default_off():
    yaml = pytest.importorskip("yaml")
    # 4.0 ships config/helm-routes.yaml.example; older trees (HELM 3.3) tracked
    # config/helm-routes.yaml itself. Check whichever this branch ships.
    ex = ROOT / "config/helm-routes.yaml.example"
    routes = yaml.safe_load((ex if ex.exists() else ROOT / "config/helm-routes.yaml").read_text())
    cfg = parse_search_config(routes["search"])
    assert cfg.enabled is False and cfg.mode == "off" and not cfg.errors
    assert cfg.providers["serper"]["enabled"] is False and cfg.providers["serper"]["stub"] is True
    assert cfg.n_default > 5 and cfg.n_max == 10      # HELM-322: more than 5 results


ROOT = Path(__file__).resolve().parent.parent
MM = {"base_url": "https://api.minimax.cn/v1", "key_env": "TEST_MM_KEY", "region": "CN",
      "search_url": "https://api.minimax.cn/v1/coding_plan/search", "search_timeout_s": 15}


@pytest.mark.parametrize("mod", ["serper", "tavily"])
def test_stub_modules_import_no_http_library(mod):
    tree = ast.parse((ROOT / f"lib/helm_search/providers/{mod}.py").read_text())
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            imported.add(("." * n.level) + (n.module or ""))
    assert imported <= {"__future__", ".base"}, imported


@pytest.mark.parametrize("cls", [SerperProvider, TavilyProvider])
def test_stub_search_raises_before_io(cls):
    with pytest.raises(ProviderDisabled) as e:
        cls().search("anything", n=5, lang=None, timeout_s=1)
    assert e.value.reason == "provider_stub"


def test_package_has_no_http_client_anywhere():
    for p in (ROOT / "lib/helm_search").rglob("*.py"):
        assert not re.search(r"^\s*(import|from)\s+(urllib|http|requests|socket|httpx|aiohttp)\b", p.read_text(), re.M), p


def test_parse_organic_shape_and_caps():
    rows = parse_organic([{"title": "t" * 300, "link": "l", "snippet": "s" * 600, "date": None}, "junk", {"title": "b"}], 5)
    assert len(rows) == 2 and len(rows[0]["title"]) == 200 and len(rows[0]["snippet"]) == 500 and rows[0]["date"] == ""
    assert parse_organic("x", 5) == [] and len(parse_organic([{}] * 9, 3)) == 3


def test_proxy_chat_lane_uses_the_one_parser():
    src = (ROOT / "helm-proxy-v2.py").read_text()
    assert "_parse_organic(organic" in src and 'item.get("snippet")' not in src


def test_minimax_provider_shapes():
    def mk(result, env=True):
        return MiniMaxProvider(dict(MM), lambda *a, **k: result, getenv=lambda k, d="": "k" if env else "")
    ok = mk((200, {"organic": [{"title": "a", "link": "https://x.y/1", "snippet": "s"}]}, {}, None, True)).search("q", n=8, lang=None)
    assert ok.status == "ok" and ok.results[0].source_engine == "minimax" and ok.results[0].region == "CN"
    assert mk((200, {"organic": []}, {}, None, True)).search("q", n=8, lang=None).status == "ok_empty"
    assert mk((503, {"error": "x"}, {}, "HTTP 503", False)).search("q", n=8, lang=None).status == "error"
    assert mk((502, {"error": "minimax_search_unreachable: boom"}, {}, "boom", False)).search("q", n=8, lang=None).status == "unreachable"
    assert mk((200, {}, {}, None, True), env=False).search("q", n=8, lang=None).error == "provider_key_missing"


