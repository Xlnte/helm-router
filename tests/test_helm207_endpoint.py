"""HELM-341: POST /v1/search contract, caller policy, response shapes, proxy splice."""
from __future__ import annotations

import json
import os
import re
import stat

import pytest

from _search_rig import FAKE_NAMES, MM, PRIORITIES, ROOT, Rig, _b, _search_cfg, rig  # noqa: F401
from lib.helm_search import contract as C, denylist, handle
from lib.helm_search.ctx import COUNTERS, build_ctx


def test_denylist_file_absent_skips_rule_and_counts(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, search=_search_cfg(guard={"denylist_file": str(tmp_path / "none.sha256")}))
    before = COUNTERS.get("search_denylist_missing_total")
    s, body = rig.call(_b("salary of Zelda Fakename"))
    assert s == 200 and COUNTERS.get("search_denylist_missing_total") == before + 1   # skipped, not fatal, counted


def test_denylist_file_hit_refuses(monkeypatch, tmp_path):
    f = tmp_path / "dl.sha256"
    f.write_text("# hashes only\n" + "\n".join(denylist.norm_hash(n) for n in FAKE_NAMES) + "\n")
    rig = Rig(monkeypatch, search=_search_cfg(guard={"denylist_file": str(f)}))
    s, body = rig.call(_b("is orion testperson hiring Acme"))   # case-insensitive after NFKC lower
    assert s == 403 and body["reason"] == "private_name" and body["stage"] == "B0" and not rig.posts



def test_stub_refused_even_when_config_row_says_enabled(rig):
    s, body = rig.call(_b(provider="serper"))
    assert s == 403 and body["reason"] == "provider_stub" and not rig.posts


def test_flag_off_refuses_with_zero_provider_calls(monkeypatch):
    rig = Rig(monkeypatch, search=_search_cfg(enabled=False))
    s, body = rig.call(_b())
    assert s == 403 and body["reason"] == "flag_off" and body["error"] == "search_refused"
    assert body["error_id"] == C.E_REFUSED and body["stage"] == "A" and not rig.posts and not rig.wr.admits


def test_missing_search_block_is_off(monkeypatch):
    rig = Rig(monkeypatch, search={})
    rig.routes.pop("search")
    rig.ctx = build_ctx(routes=lambda: rig.routes, priorities=lambda: PRIORITIES, log_line=lambda e: None,
                        spark_only=lambda: False, gate_enabled=lambda: True, isolation_mode=lambda: "TRAFFIC",
                        is_memory_floor=lambda a: False, is_sovereignty_blocked=lambda a: False,
                        never_cloud_flag=lambda v: False, resolve_priority=lambda a, e: 4, cloud_wr=rig.wr,
                        client_alive=lambda: None, client_gone_body=lambda *a, **k: {}, json_post_bearer=None)
    assert handle(rig.ctx, _b())[1]["reason"] == "flag_off"


def test_no_ctx_is_503_not_a_crash():
    s, body = handle(None, _b())
    assert s == 503 and body["error_id"] == C.E_UNAVAILABLE


def test_canary_gate(monkeypatch):
    rig = Rig(monkeypatch, search=_search_cfg(mode="canary"))
    assert rig.call(_b())[1]["reason"] == "not_canary"
    assert rig.call(_b(agent_id="helm-search-canary"))[0] == 200


def test_guard_only_runs_b0_and_makes_no_provider_call(monkeypatch):
    rig = Rig(monkeypatch, search=_search_cfg(mode="guard_only"))
    s, body = rig.call(_b(), guards=False)
    assert s == 200 and body["guard_only"] is True and body["verdict"]["stages"] == ["B0"] and body["verdict"]["complete"] is False
    assert not rig.posts
    assert rig.call(_b("write me a poem"), guards=False)[1]["reason"] == "not_a_search" and not rig.posts


def test_guards_unbuilt_fails_closed_no_provider_call(rig):
    s, body = rig.call(_b(), guards=False)
    assert s == 403 and body["reason"] == "guard_unavailable" and not rig.posts and not rig.wr.admits


@pytest.mark.parametrize("flags,body,reason", [
    ({"spark_only": True}, {}, "spark_only"),
    ({"gate": False}, {}, "panic_gate_closed"),
    ({"isolation": "OFF"}, {}, "isolation_off"),
    ({}, {"agent_id": "unknown"}, "no_agent_id"),
    ({}, {"agent_id": ""}, "no_agent_id"),
    ({}, {"agent_id": "example-memory-api"}, "memory_floor"),
    ({}, {"agent_id": "bge-embed-job"}, "embedder_caller"),
    ({}, {"never_cloud": True}, "never_cloud_request"),
    ({}, {"never_cloud": "maybe"}, "never_cloud_request"),   # malformed => stay local
])
def test_policy_refusals(monkeypatch, flags, body, reason):
    rig = Rig(monkeypatch, **flags)
    s, out = rig.call(_b(**body))
    assert s == 403 and out["reason"] == reason and not rig.posts


def test_sovereignty_blocked_callers_may_search_pafq1_but_flag_restores_block(monkeypatch):
    rig = Rig(monkeypatch)
    assert rig.call(_b(agent_id="example-cabinet-vp"))[0] == 200            # operator Q1: open
    rig2 = Rig(monkeypatch, search=_search_cfg(respect_sovereignty_block=True))
    assert rig2.call(_b(agent_id="example-cabinet-vp"))[1]["reason"] == "blocked_caller"
    assert rig2.call(_b(agent_id="example-memory"))[1]["reason"] == "memory_floor"   # floor stays closed either way
    assert rig.call(_b(agent_id="example-memory-index-canon"))[1]["reason"] == "memory_floor"


@pytest.mark.parametrize("bad,field", [({"q": ""}, "q"), ({"q": 5}, "q"), ({"n": 0}, "n"), ({"n": 11}, "n"),
                                       ({"n": True}, "n"), ({"verify": "x"}, "verify"), ({"provider": "a b"}, "provider"),
                                       ({"priority": 9}, "priority")])
def test_bad_request_400(rig, bad, field):
    s, out = rig.call(_b(**bad))
    assert s == 400 and out["error_id"] == C.E_BADREQ and out["field"] == field and not rig.posts


def test_non_object_body_is_400(rig):
    assert handle(rig.ctx, ["q"])[0] == 400


def test_provider_unknown_and_disabled(rig):
    assert rig.call(_b(provider="nope"))[1]["reason"] == "provider_unknown"
    assert rig.call(_b(provider="searxng"))[1]["reason"] == "provider_unknown"   # crosscheck seam: not built
    rig.ctx.registry.get("minimax").enabled = False
    assert rig.call(_b())[1]["reason"] == "provider_disabled"


def test_success_shape_tags_every_row_and_never_logs_query(rig):
    q = "latest NVIDIA DGX Spark firmware release"
    s, out = rig.call(_b(q, n=8))
    assert s == 200 and out["ok"] is True and out["provider"] == "minimax" and out["region"] == "CN"
    assert out["provider_class"] == "EXTERNAL_CLOUD_CN" and out["search_status"] == "ok"
    assert [r["tag"] for r in out["results"]] == ["unverified", "unverified"]      # D seam: never untagged
    assert out["verification"]["inbound"]["status"] == "not_built"
    assert out["verification"]["inbound"]["counts"] == {"confirmed": 0, "disputed": 0, "unverified": 2}
    assert out["query_sha12"] == C.q_sha12(q) and out["disclaimer"].startswith("Answered by MiniMax M3")
    assert rig.posts[0]["body"] == {"q": q} and rig.wr.admits == [("cloud:minimax", 4)] and rig.wr.releases == ["cloud:minimax"]
    assert q not in json.dumps(rig.events)                       # route.jsonl discipline: hash only
    assert q not in json.dumps({k: v for k, v in out.items() if k != "results"})


def test_ok_empty_is_a_200_and_provider_failure_never_is(rig):
    rig.organic = []
    s, out = rig.call(_b())
    assert s == 200 and out["search_status"] == "ok_empty" and out["results"] == []
    rig.post_result = (503, {"error": "busy"}, {}, "HTTP 503: busy", False)
    s, out = rig.call(_b())
    assert s == 502 and out["error"] == "search_failed" and out["error_id"] == C.E_UPSTREAM and out["upstream_status"] == 503
    assert rig.wr.admits == rig.wr.admits and len(rig.wr.releases) == len(rig.wr.admits)   # slot always released


def test_outbound_only_skips_inbound_but_still_tags(rig):
    s, out = rig.call(_b(verify="outbound_only"))
    assert s == 200 and out["verification"]["inbound"]["status"] == "skipped_by_caller" and {r["tag"] for r in out["results"]} == {"unverified"}


def test_client_gone_in_cloud_room_is_499(rig):
    rig.wr.result = None
    s, out = rig.call(_b())
    assert s == 499 and not rig.posts


def test_deadline_is_504(monkeypatch):
    rig = Rig(monkeypatch, search=_search_cfg(deadline_s=0.005))
    rig.post_delay = 0.05
    s, out = rig.call(_b())
    assert s == 504 and out["error_id"] == C.E_TIMEOUT and out["stage"] == "provider"


def test_handler_bug_is_shaped_500_not_a_traceback(rig):
    rig.ctx.cloud_wr = None
    s, out = rig.call(_b())
    assert s == 500 and out["error_id"] == C.E_INTERNAL
    assert any(e["event"] == "search_internal_error" for e in rig.events)


def test_refusal_reasons_are_a_closed_set():
    with pytest.raises(AssertionError):
        C.refusal_body(C.Refusal("A", "made_up", "x"), "r")



def test_audit_written_only_for_b_stage_refusals_mode_0600(monkeypatch, tmp_path):
    f = tmp_path / "search-refused.jsonl"
    rig = Rig(monkeypatch, search=_search_cfg(refused_audit={"plaintext_file": str(f)}))
    rig.call(_b("write a poem about the sea"))                       # B0 refusal -> audited
    rig.call(_b(), guards=False)                                     # B1 guard_unavailable -> NOT audited (HELM-343 D-3)
    rig.call(_b(), guards=True)                                      # passed -> NOT audited
    rig.call(_b(agent_id="example-memory"))                              # stage A -> NOT audited
    lines = [json.loads(x) for x in f.read_text().splitlines()]
    assert [x["reason"] for x in lines] == ["not_a_search"] and lines[0]["q"] == "write a poem about the sea"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600



def test_proxy_splice_wires_the_endpoint():
    src = (ROOT / "helm-proxy-v2.py").read_text()
    assert 'if path in ("/v1/search", "/search"):' in src and "_search_handle(_SEARCH_CTX, body, self.headers)" in src
    assert re.search(r'_IDENTITY_HEADER_PATHS = frozenset\(\(.*"/v1/search", "/search"', src, re.S)
    assert "_SEARCH_CTX = _search_build_ctx(" in src and "_SEARCH_CTX = None" in src
    # splice sits before the chat/embeddings dispatch
    assert src.index('_search_handle(_SEARCH_CTX, body') < src.index("return self._handle_embeddings(body, started, path=path)")
