"""HELM-322 (HELM 3.3): /v1/search for example-graph - review FIX-NOW 1-3 + design D3/D4/D5/D7.

No network: the provider POST is the recording fake in _search_rig. One test per fix and one per
new failure path (decision 20261030 half-count rule)."""
from __future__ import annotations

import json
import time
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import pytest

from _search_rig import Rig, _b, _search_cfg
from lib.helm_search import contract as C, handle
from lib.helm_search.config import parse_search_config
from lib.helm_search.ctx import COUNTERS
from lib.helm_search.providers.minimax import retry_after_s

EXAMPLE_GRAPH = "example-graph"


# ---- FIX-NOW-1: the refused-query audit never writes the matched secret / PII ---------------------
@pytest.mark.parametrize("q, reason, leaked", [
    ("what is sk-abcdef1234567890 used for", "secret_pattern", "sk-abcdef"),
    ("who lives at 12 Elm Street Boston", "pii_pattern", "12 Elm Street"),
])
def test_audit_masks_secret_and_pii_spans(monkeypatch, tmp_path, q, reason, leaked):
    f = tmp_path / "refused.jsonl"
    rig = Rig(monkeypatch, search=_search_cfg(refused_audit={"plaintext_file": str(f)}))
    s, body = rig.call(_b(q))
    assert s == 403 and body["reason"] == reason and not rig.posts
    line = json.loads(f.read_text().strip())
    assert f"[REDACTED:{reason}]" in line["q"] and leaked not in line["q"]


# ---- FIX-NOW-2: outbound-stage 504 counted + logged; no-ctx 503 counted --------------------------
def test_outbound_stage_timeout_is_counted_and_logged(monkeypatch):
    rig = Rig(monkeypatch, search=_search_cfg(deadline_s=0.01))
    rig.ctx.guards = lambda ctx, req, rid: time.sleep(0.05)      # guards finish after the deadline
    before = COUNTERS.get("search_timeout_total", stage="outbound")
    s, out = handle(rig.ctx, _b())
    assert s == 504 and out["stage"] == "outbound" and not rig.posts
    assert COUNTERS.get("search_timeout_total", stage="outbound") == before + 1
    assert any(e["event"] == "search_timeout" and e["stage"] == "outbound" for e in rig.events)


def test_no_ctx_503_is_counted():
    before = COUNTERS.get("search_unavailable_total")
    assert handle(None, _b())[0] == 503
    assert COUNTERS.get("search_unavailable_total") == before + 1


# ---- FIX-NOW-3: unconfigured provider is a refusal (query never left the box), not a 502 ---------
def test_provider_without_key_is_403_provider_not_configured(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.delenv("TEST_MM_KEY")
    s, out = rig.call(_b())
    assert s == 403 and out["stage"] == "C" and out["reason"] == "provider_not_configured"
    assert not rig.posts and not rig.wr.admits


# ---- D5: upstream 429 -> 429 search_rate_limited, retry_after_s, counted, never retried ----------
def test_upstream_429_is_rate_limited_shape_not_502(monkeypatch):
    rig = Rig(monkeypatch)
    rig.post_result = (429, {"error": {"type": "rate_limit_error"}}, {"retry-after": "30"},
                       "HTTP 429: rate_limit_error", False)
    before = COUNTERS.get("search_rate_limited_total", provider="minimax")
    q = "CNIPA 专利代理师 查询"
    s, out = rig.call(_b(q, agent_id=EXAMPLE_GRAPH, priority=5, verify="outbound_only"))
    assert s == 429 and out["error"] == "search_rate_limited" and out["error_id"] == C.E_RATE_LIMITED
    assert out["retry_after_s"] == 30.0 and out["provider"] == "minimax" and out["ok"] is False
    assert len(rig.posts) == 1                                           # HELM does not retry
    assert COUNTERS.get("search_rate_limited_total", provider="minimax") == before + 1
    ev = [e for e in rig.events if e["event"] == "search_provider_call"][-1]
    assert ev["upstream_status"] == 429 and ev["status"] == "rate_limited"
    assert q not in json.dumps(rig.events, ensure_ascii=False)          # hashes only in route.jsonl


def test_retry_after_parsing_seconds_date_and_garbage():
    assert retry_after_s({"Retry-After": "12"}) == 12.0
    when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True)
    assert 80 <= retry_after_s({"Retry-After": when}) <= 91
    assert retry_after_s({"Retry-After": "soon"}) is None and retry_after_s({}) is None   # never a guess


# ---- D3/D4/D7: example-graph shape - raw_count, outbound_only, hints, provenance -------------------------
def test_example_graph_request_returns_raw_count_provenance_and_no_hints(monkeypatch):
    organic = [{"title": f"T{i}", "link": f"https://x{i}.example/", "snippet": "s", "date": ""} for i in range(12)]
    rig = Rig(monkeypatch, organic=organic)
    s, out = rig.call(_b("日本特許庁 弁理士会 一覧", agent_id=EXAMPLE_GRAPH, priority=5, n=10, lang="ja",
                         verify="outbound_only"))
    assert s == 200 and out["search_status"] == "ok" and len(out["results"]) == 10 and out["raw_count"] == 12
    assert out["region"] == "CN" and out["disclaimer"].startswith("Answered by MiniMax")
    assert out["verification"]["inbound"]["status"] == "skipped_by_caller"
    assert {r["tag"] for r in out["results"]} == {"unverified"}
    assert out["provider_hints_applied"] == [] and rig.posts[0]["body"] == {"q": "日本特許庁 弁理士会 一覧"}
    ev = [e for e in rig.events if e["event"] == "search_provider_call"][-1]
    assert ev["raw_count"] == 12 and ev["agent_id"] == EXAMPLE_GRAPH


def test_extra_fields_pass_through_and_cannot_override_q(monkeypatch):
    cfg = _search_cfg()
    cfg["providers"]["minimax"]["extra_fields"] = {"region": "jp", "q": "hijack"}
    rig = Rig(monkeypatch, search=cfg)
    assert rig.call(_b())[0] == 200
    assert rig.posts[0]["body"] == {"region": "jp", "q": "latest NVIDIA DGX Spark firmware release"}


def test_extra_fields_not_a_mapping_is_a_config_error_and_ignored():
    cfg = parse_search_config({"enabled": True, "mode": "canary",
                               "providers": {"minimax": {"enabled": True, "extra_fields": ["x"]}}})
    assert cfg.providers["minimax"]["extra_fields"] == {} and any("extra_fields" in e for e in cfg.errors)


# ---- the floor still holds for the new caller's neighbours ---------------------------------------
def test_canary_without_guards_fails_closed_for_example_graph(monkeypatch):
    rig = Rig(monkeypatch, search=_search_cfg(mode="canary", canary_agents=[EXAMPLE_GRAPH]))
    s, out = rig.call(_b(agent_id=EXAMPLE_GRAPH, priority=5), guards=False)     # HELM-343 not built
    assert s == 403 and out["reason"] == "guard_unavailable" and not rig.posts
