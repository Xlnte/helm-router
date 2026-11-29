"""HELM-201 (MiniMax M3 cloud lane) + HELM-202 (OpenAI tool_calls shape) +
the operator "ORDER HELM HEADER" (X-HELM-Agent / X-HELM-Priority) + decision 20261006 memory
thermal reserve — unit tests.

SAFETY (same harness as test_helm148_cloud_gate.py): the proxy module is NEVER
imported. Functions and constants are AST-extracted from the source and exec'd in
an isolated namespace; every network call (_json_post_bearer) and the cloud
WaitingRoom are stubs that RECORD. No port is bound, no live config is read, no
key is read (os.environ is monkeypatched per test).

Run:  HELM201_SRC=<copy> python3 -m pytest tests/test_helm201_minimax.py -q
"""
import ast
import json
import os
import re
import threading
import time
import uuid
import urllib.parse
import itertools
import collections
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SRC = Path(os.environ.get("HELM201_SRC") or
            (Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"))

_WANTED_FUNCS = {
    # HELM-201 lane
    "_minimax_gate", "_cloud_policy_for", "_agent_is_memory_floor", "_minimax_tier_spec",
    "_live_patterns", "_message_text", "_last_user_text", "_live_route_apply",
    "_prepend_cloud_lane", "_minimax_shape", "_call_minimax", "_cfg_int",
    "_cloud_refusal_extras",   # HELM-207
    # shared blocks it reuses
    "_agent_is_sovereignty_blocked", "_agent_is_blocked_caller", "_agent_is_crm_caller", "_conf_csv",
    "_is_embedder_model", "_never_cloud_flag", "_never_cloud_registered", "_roster_match",
    "_apply_semantic_model_chat", "_resolve_semantic_model_embed", "_semantic_models_cfg",
    "_semantic_unknown_body", "_strip_reserved_grant_keys", "_provider_class", "_extract_usage",
    "_count_tokens",
    # header identity
    "_hdr_get", "_apply_identity_headers", "identify",
    # HELM-208
    "_any_identity_blocked",
    # HELM-202
    "_openai_tool_calls", "_ollama_tool_calls_in", "_translate_response",
    # ThermalGate.acquire coerces priority
    "_prio_num",
    # HELM-357 (cloud-only answers)
    "_cloud_fallback_enabled", "_cloud_fallback_mode", "_cloud_fallback_fields",
    "_cloud_terminal_shape", "_cloud_upstream_reason", "_retry_after_s", "_bump",
    "_validate_route_body", "_rv_cfg", "_rv_snip",
}
_WANTED_CLASSES = {"ThermalGate"}
_WANTED_CONSTS = {
    "_MINIMAX_PROVIDER", "_MINIMAX_TIER", "_CLOUD_LANE_EXPLICIT", "_CLOUD_LANE_LIVE",
    "_CLOUD_POLICY_DEFAULT", "_CLOUD_POLICY_SHARED", "_CLOUD_POLICY_RE", "_MINIMAX_MEMORY_FLOOR",
    "_MINIMAX_NON_IDENTITIES", "_MINIMAX_DISCLAIMER_DEFAULT", "_THINK_RE",
    "_LIVE_SYSTEM_PROMPT", "_LIVE_PATTERNS_CACHE",
    "_HELM_AGENT_HEADER", "_HELM_PRIORITY_HEADER", "_HDR_AGENT_RE", "_IDENTITY_HEADER_PATHS",
    "_HELM_LIVE_ROUTE_HEADER", "_LIVE_ROUTE_HEADER_PATHS",
    "_NEVER_CLOUD_FALSE", "_NEVER_CLOUD_TRUE", "_CLOUD_ESCAPE_SOVEREIGNTY_BLOCK",
    "_CRM_IDENTITY_TOKENS", "_RESERVED_GRANT_KEYS", "_CLOUD_PROVIDERS", "_SEMANTIC_PREFIX",
    "_PINNED_LOCAL_TOKENS_DEFAULT",
    "_CLIENT_GONE_ERROR",
    # HELM-357
    "_CLOUD_FALLBACK_NONE", "_CLOUD_FALLBACK_LOCAL", "_CLOUD_FALLBACK_FIELD",
    "_CLOUD_NOT_SERVED_ERROR", "_CLOUD_FALLBACK_KILL_SWITCH", "_CLOUD_REASON_THINKING",
    "_CLOUD_REASON_RATE", "_CLOUD_REASON_QUOTA", "_CLOUD_REASON_TIMEOUT", "_CLOUD_REASON_OVERLOADED",   # HELM-361
    "_CLOUD_REASON_UPSTREAM", "_CLOUD_REASON_UNREACHABLE", "_CLOUD_REASON_KEY",
    "_CLOUD_REASON_STATUS", "_CLOUD_MINIMAX_ERRORS", "_RV_ID_RE", "_RV_CTRL_RE", "_RV_ALLOWED_ROLES", "_RV_ID_FIELDS",
    "_TASK_TYPE_ALIASES", "_UPSTREAM_INTERNAL_KEYS",
}

PROMPT_MARKER = "PROMPT-TEXT-MUST-NEVER-BE-LOGGED-9c1e"
DISCLAIMER = ("Answered by MiniMax M3 via minimax.cn (China API): answers follow China's "
              "rules; some political questions get no answer; may be China-centric.")

MINIMAX_CFG = {
    "base_url": "https://api.minimax.cn/v1", "key_env": "MINIMAX_CN_API_KEY",
    "model": "MiniMax-M3", "search_url": "https://api.minimax.cn/v1/coding_plan/search",
    "timeout_s": 180, "search_timeout_s": 15, "search_results": 5,
    "min_completion_tokens": 4096, "max_inflight": 4, "disclaimer": DISCLAIMER,
}
ROUTES = {
    "tiers": {
        "CLOUD_MINIMAX": {"provider": "minimax", "model": "MiniMax-M3", "context_window": 131072},
        "LOCAL_HEAVY": {"provider": "ollama", "model": "big-local"},
        "LOCAL_MID": {"provider": "ollama", "model": "mid-local"},
        "CLOUD_FREE": {"provider": "openrouter", "model": "x/y:free", "modality": "free"},
    },
    "cloud_providers": {"minimax": MINIMAX_CFG},
    "semantic_models": {
        "helm/cloud": {"classification": "synthesis", "cloud_lane": "explicit"},
        "helm/large": {"classification": "synthesis"},
        "helm/embed": {"embed_model": "nomic-embed-text"},
    },
    "live_routing": {"enabled": True, "max_user_chars": 2000,
                     "patterns": [r"\bweather\b", r"\bright now\b", r"\b(latest|breaking) news\b",
                                  r"\b(stock|share) price\b"]},
    "abliterated_only": {"agent_substrings": ["vp-", "example-cabinet"]},
}
PRIORITIES = {
    "_default": 6,
    "map": {"example-chat": 3, "example-memory": 2, "example-memory-index-canon": 2, "tenant-app": 4},
    "never_cloud": ["example-chat-gateway", "example-memory", "example-memory-index", "example-memory-search", "example-memory-augment", "example-memory-chain",
                    "example-memory-bridge", "embed"],
    "memory_roster": ["example-memory-chain", "example-memory", "example-memory-augment", "example-memory-search", "example-memory-bridge", "example-memory-index"],
    # HELM-207 (v3.2): an identity with no row is `never`; "example-chat" is a registered opt-in
    "cloud_policy": {"example-chat": "shared:minimax", "example-memory": "never", "example-memory-index-canon": "never", "tenant-app": "own:tenant",
                     "derek-app": "own-then-shared:derek", "nope-app": "never"},
}


class _FakeWR:
    def __init__(self):
        self.admits = []
        self.releases = []
        self.cap = 4
        self.admit_result = True

    def admit(self, model, priority, timeout=None, aging_floor=None, wr_ctx=None, alive=None):
        self.admits.append((model, priority))
        return self.admit_result

    def release(self, model):
        self.releases.append(model)

    def set_cap(self, cap):
        self.cap = cap


def _load(monkeypatch):
    monkeypatch.delenv("USE_SPARK_LLMS_ONLY", raising=False)
    monkeypatch.setenv("MINIMAX_CN_API_KEY", "sk-test-never-logged")
    tree = ast.parse(_SRC.read_text())
    keep = []
    for node in tree.body:
        if ((isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS)
                or (isinstance(node, ast.ClassDef) and node.name in _WANTED_CLASSES)):
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    missing = (_WANTED_FUNCS | _WANTED_CLASSES) - got
    assert not missing, f"missing from {_SRC}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events, http = [], []
    state = {"spark_only": False, "gate": True, "isolation": "TRAFFIC",
             "http_response": None, "search_response": None}

    def _fake_post(url, api_key, body, timeout_s, unreachable_label="x"):
        http.append({"url": url, "body": json.loads(json.dumps(body)), "timeout": timeout_s,
                     "key_len": len(api_key)})
        if "coding_plan/search" in url:
            r = state["search_response"]
        else:
            r = state["http_response"]
        if r is None:
            return 502, {"error": f"{unreachable_label}: refused"}, {}, "refused", False
        return r

    ns = {
        "__name__": "helm201_test_ns",
        "os": os, "re": re, "json": json, "time": time, "uuid": uuid, "threading": threading,
        "itertools": itertools, "_collections": collections, "urllib": urllib,
        "datetime": datetime, "timezone": timezone, "Path": Path,
        "_hashlib": __import__("hashlib"),
        "_routes": json.loads(json.dumps(ROUTES)),
        "_priorities": json.loads(json.dumps(PRIORITIES)),
        "_conf": {"HELM_PINNED_LOCAL_TOKENS": "example-cabinet,example-dispatcher"},
        "_metrics_lock": threading.Lock(), "_METRICS": {},   # HELM-207 refusal counter
        "_enc": None,
        "log_line": lambda ev: events.append(dict(ev)),
        "_spark_only_enabled": lambda: state["spark_only"],
        "_gate_enabled": lambda: state["gate"],
        "_isolation_mode": lambda: state["isolation"],
        "_is_memory_critical_caller": lambda a: any(
            str(a or "").lower().startswith(t) for t in PRIORITIES["memory_roster"]),
        "_json_post_bearer": _fake_post,
        "_parse_organic": __import__("lib.helm_search.providers.minimax", fromlist=["x"]).parse_organic,  # HELM-207
        "_CLOUD_WR": _FakeWR(),
        "_client_alive": lambda: True,
        "_client_gone_body": lambda where, waited, *a, **kw: {"error": "CLIENT_GONE", "where": where},
        "_events": events, "_http": http, "_state": state,
    }
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent (test_helm148)
    return ns


@pytest.fixture
def ns(monkeypatch):
    return _load(monkeypatch)


def _body(agent="example-chat", lane=None, **kw):
    b = {"agent_id": agent, "messages": [{"role": "user", "content": PROMPT_MARKER + " hello"}]}
    if lane:
        b["_cloud_lane"] = lane
    b.update(kw)
    return b


def _ids(*ids):
    return list(ids)


# ---------------------------------------------------------------------------
# U1 gate: default policy admits a plain app caller; order of refusals
# ---------------------------------------------------------------------------

def test_u1_default_policy_admits_plain_caller(ns):
    ok, reason, pkey = ns["_minimax_gate"](_body(), _ids("example-chat"), ("helm/cloud",))
    assert (ok, reason, pkey) == (True, "ok", "minimax")


def test_u1_never_cloud_registered_caller_is_NOT_blocked_by_registration(ns):
    # example-chat-gateway is in census never_cloud (HELM-148 GENERAL cloud) — the MiniMax
    # lane is governed by cloud_policy, not by that list (decision 20261006).
    ok, reason, _ = ns["_minimax_gate"](_body("example-chat-gateway"), _ids("example-chat-gateway"), ())
    assert ok and reason == "ok"


def test_u2_memory_floor_above_policy(ns):
    # Force a permissive policy for a memory id; the floor still refuses.
    ns["_priorities"]["cloud_policy"]["example-memory-index-canon"] = "shared:minimax"
    for aid in ("example-memory-index-canon", "example-memory-v2-pilot", "x-embed", "example-memory", "example-memory-bridge", "Example-Memory-Augment"):
        ok, reason, _ = ns["_minimax_gate"](_body(aid), _ids(aid), ())
        assert (ok, reason) == (False, "memory_floor"), aid


def test_u2_memory_floor_on_any_identity(ns):
    ok, reason, _ = ns["_minimax_gate"](_body(), _ids("example-chat", "example-memory"), ())
    assert (ok, reason) == (False, "memory_floor")


def test_u3_fallback_labels_are_not_identities(ns):
    for aid in ("", "unknown", "legacy", "legacy-generate", None):
        ok, reason, _ = ns["_minimax_gate"](_body(aid), _ids(aid), ())
        assert (ok, reason) == (False, "no_agent_id"), repr(aid)


def test_u4_sovereignty_abliterated_crm_blocked(ns):
    for aid in ("crm-tg", "example_crm-sync", "vp-finance", "example-cabinet-president", "tg-crm"):
        ok, reason, _ = ns["_minimax_gate"](_body(aid), _ids(aid), ())
        assert (ok, reason) == (False, "blocked_caller"), aid


def test_u5_callers_own_explicit_never_cloud_wins(ns):
    for val in (True, "yes", "1", "malformed", 2):
        b = _body(); b["_never_cloud_raw"] = val
        ok, reason, _ = ns["_minimax_gate"](b, _ids("example-chat"), ())
        assert (ok, reason) == (False, "never_cloud_request"), repr(val)
    # the RAW stash wins over the resolved (registration-ORed) value
    b = _body(); b["_never_cloud_raw"] = False; b["never_cloud"] = True
    assert ns["_minimax_gate"](b, _ids("example-chat"), ())[0] is True
    # no stash at all: the body value is used (conservative)
    b = _body(); b["never_cloud"] = True
    assert ns["_minimax_gate"](b, _ids("example-chat"), ())[1] == "never_cloud_request"


def test_u6_kill_switches(ns):
    st = ns["_state"]
    st["spark_only"] = True
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "spark_only"
    st["spark_only"] = False; st["gate"] = False
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "panic_gate_closed"
    st["gate"] = True; st["isolation"] = "OFF"
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "isolation_off"
    st["isolation"] = "TESTING"
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[0] is True  # TESTING allowed


def test_u6_embedder_model_refused(ns):
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ("nomic-embed-text",))[1] == "embedder"
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ("helm/embed",))[1] == "embedder"


def test_u7_policy_variants(ns):
    g = ns["_minimax_gate"]
    assert g(_body("nope-app"), _ids("nope-app"), ())[1] == "policy_never"
    assert g(_body("tenant-app"), _ids("tenant-app"), ())[1] == "own_provider_unavailable"
    ok, reason, pkey = g(_body("derek-app"), _ids("derek-app"), ())
    assert (ok, pkey) == (True, "minimax")          # own-then-shared falls to shared
    # most restrictive across ids: never wins
    assert g(_body(), _ids("example-chat", "nope-app"), ())[1] == "policy_never"
    # own:<p> resolves when the provider block exists with a key_env
    ns["_routes"]["cloud_providers"]["tenant"] = {**MINIMAX_CFG, "key_env": "MINIMAX_KEY_TENANT"}
    os.environ["MINIMAX_KEY_TENANT"] = "k"
    try:
        assert g(_body("tenant-app"), _ids("tenant-app"), ())[2] == "tenant"
    finally:
        os.environ.pop("MINIMAX_KEY_TENANT", None)


def test_u7_malformed_policy_fails_closed_and_logs(ns):
    ns["_priorities"]["cloud_policy"]["example-chat"] = "shared:everything"
    ok, reason, _ = ns["_minimax_gate"](_body(), _ids("example-chat"), ())
    assert (ok, reason) == (False, "policy_never")
    assert any(e["event"] == "cloud_policy_malformed" for e in ns["_events"])


def test_u7_policy_map_absent_means_default(ns):
    ns["_priorities"].pop("cloud_policy")
    # HELM-207: no map at all = the default, and the default is `never`
    assert ns["_cloud_policy_for"](["example-chat"]) == ("never", "default")
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "policy_never"


def test_u8_key_missing_refused(ns, monkeypatch):
    monkeypatch.delenv("MINIMAX_CN_API_KEY", raising=False)
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "provider_key_missing"
    monkeypatch.setenv("MINIMAX_CN_API_KEY", "   ")
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "provider_key_missing"


def test_u8_provider_not_configured(ns):
    ns["_routes"]["cloud_providers"] = {}
    assert ns["_minimax_gate"](_body(), _ids("example-chat"), ())[1] == "provider_not_configured"


# ---------------------------------------------------------------------------
# U9 live detector
# ---------------------------------------------------------------------------

def _live(ns, text, **kw):
    b = {"agent_id": "example-chat", "live_route": "auto",
         "messages": [{"role": "system", "content": "weather is a word in the system prompt"},
                      {"role": "user", "content": text}]}
    b.update(kw)
    ns["_live_route_apply"](b)
    return b


def test_u9_detector_matches_last_user_message_only(ns):
    b = _live(ns, "what's the weather in Boston right now")
    assert b.get("_cloud_lane") == "live_auto" and "live_route" not in b
    ev = [e for e in ns["_events"] if e["event"] == "live_route_detect"][-1]
    assert ev["matched"] is True and ev["rule"] == r"\bweather\b"
    assert PROMPT_MARKER not in json.dumps(ev) and "Boston" not in json.dumps(ev)
    b = _live(ns, "refactor the current directory code")
    assert "_cloud_lane" not in b
    b = _live(ns, "x" * 2500 + " weather")          # too long: never live
    assert "_cloud_lane" not in b
    b = _live(ns, "ok")                              # live word only in system prompt
    assert "_cloud_lane" not in b


def test_u9_detector_is_opt_in_and_pops_the_flag(ns):
    b = {"agent_id": "example-chat", "messages": [{"role": "user", "content": "weather now"}]}
    ns["_live_route_apply"](b)
    assert "_cloud_lane" not in b and not [e for e in ns["_events"] if e["event"] == "live_route_detect"]
    b = _live(ns, "weather now", live_route="AUTO")
    assert b.get("_cloud_lane") == "live_auto"
    b = _live(ns, "weather now", live_route=True)   # not the string "auto": ignored, popped
    assert "_cloud_lane" not in b and "live_route" not in b


def test_u9_detector_disabled_or_explicit_lane_set(ns):
    b = _live(ns, "weather now", _cloud_lane="explicit")
    assert b["_cloud_lane"] == "explicit"
    ns["_routes"]["live_routing"]["enabled"] = False
    b = _live(ns, "weather now")
    assert "_cloud_lane" not in b


def test_u9_content_parts_and_prompt_bodies(ns):
    assert ns["_last_user_text"]({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "weather"}, {"type": "image_url", "image_url": {}}]}]}) == "weather"
    assert ns["_last_user_text"]({"prompt": "stock price of X"}) == "stock price of X"
    assert ns["_last_user_text"]({"messages": []}) == ""


def test_u9_invalid_pattern_skipped_and_logged(ns):
    ns["_routes"]["live_routing"]["patterns"] = ["(", r"\bweather\b"]
    ns["_LIVE_PATTERNS_CACHE"]["routes_id"] = None
    b = _live(ns, "weather now")
    assert b.get("_cloud_lane") == "live_auto"
    assert any(e["event"] == "live_route_pattern_invalid" for e in ns["_events"])


# ---------------------------------------------------------------------------
# U10/U11 shaping: think strip, disclaimer, sources, provenance
# ---------------------------------------------------------------------------

def _resp(content, tool_calls=None, reasoning=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    return {"choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4}}


def test_u10_think_stripped_and_reasoning_popped(ns):
    r, meta = ns["_minimax_shape"](_resp("<think>a\nb</think>OK", reasoning="rc"), MINIMAX_CFG,
                                   "explicit", None, "MiniMax-M3", "minimax", "api.minimax.cn")
    assert r["choices"][0]["message"]["content"].startswith("OK\n\n")
    assert "reasoning_content" not in r["choices"][0]["message"]
    assert meta["think_stripped"] and meta["reasoning_chars"] == 2 and meta["think_chars"] > 0


def test_u10_unterminated_think_is_not_an_answer(ns):
    r, meta = ns["_minimax_shape"](_resp("<think>abc"), MINIMAX_CFG, "explicit", None,
                                   "MiniMax-M3", "minimax", "h")
    assert r is None and meta["think_stripped"]


def test_u11_disclaimer_once_sources_only_with_results(ns):
    r, meta = ns["_minimax_shape"](_resp("Sunny."), MINIMAX_CFG, "live_auto",
                                   [{"title": "T", "link": "https://x/1"}], "MiniMax-M3", "minimax", "h")
    c = r["choices"][0]["message"]["content"]
    assert c.count(DISCLAIMER) == 1 and c.endswith("Sources: T <https://x/1>")
    assert meta["disclaimer_appended"] is True
    assert r["helm_provenance"]["region"] == "CN" and r["helm_provenance"]["lane"] == "live_auto"
    assert r["helm_provenance"]["web_search"] == {"used": True, "results": 1}
    assert r["_meta"]["headers"]["X-Helm-Provider-Region"] == "CN"
    r2, _ = ns["_minimax_shape"](_resp("Sunny."), MINIMAX_CFG, "explicit", [], "M", "minimax", "h")
    assert "Sources:" not in r2["choices"][0]["message"]["content"]


def test_u11_no_disclaimer_on_tool_calls_turn(ns):
    tc = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    r, meta = ns["_minimax_shape"](_resp("", tool_calls=tc), MINIMAX_CFG, "explicit", None,
                                   "M", "minimax", "h")
    assert r is not None and meta["disclaimer_appended"] is False
    assert DISCLAIMER not in (r["choices"][0]["message"]["content"] or "")


# ---------------------------------------------------------------------------
# U12 _call_minimax: upstream body allow-list, search, failures, concurrency
# ---------------------------------------------------------------------------

def _ok_http(content="<think>t</think>Answer."):
    return (200, _resp(content), {}, None, True)


def test_u12_upstream_body_allowlist_explicit_lane(ns):
    ns["_state"]["http_response"] = _ok_http()
    p = {"agent_id": "example-chat", "user": "example-chat", "priority": 3, "never_cloud": False,
         "_never_cloud_raw": False, "task_type": "x", "app_id": "a", "options": {"num_ctx": 1},
         "_cloud_lane": "explicit", "_semantic_model": "helm/cloud", "model": "helm/cloud",
         "messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": PROMPT_MARKER}],
         "tools": [{"type": "function", "function": {"name": "f"}}], "tool_choice": "auto",
         "temperature": 0.2, "top_p": 0.9, "max_tokens": 100, "stream": True}
    status, resp = ns["_call_minimax"](ROUTES["tiers"]["CLOUD_MINIMAX"], p, "minimax",
                                       {"agent_id": "example-chat"})
    assert status == 200
    sent = ns["_http"][-1]["body"]
    assert set(sent) == {"model", "messages", "stream", "max_tokens", "temperature", "top_p",
                         "tools", "tool_choice"}
    assert sent["stream"] is False and sent["max_tokens"] == 4096 and sent["model"] == "MiniMax-M3"
    assert sent["messages"][0]["content"] == "SYS"  # explicit lane keeps the caller's context
    assert "reasoning_split" not in sent              # unverified param stays off by default
    assert ns["_http"][-1]["url"] == "https://api.minimax.cn/v1/chat/completions"
    assert ns["_http"][-1]["timeout"] == 180
    assert resp["choices"][0]["message"]["content"].startswith("Answer.\n\n" + DISCLAIMER)
    ev = [e for e in ns["_events"] if e["event"] == "cloud_minimax_call"][-1]
    assert ev["ok"] is True and ev["provider_class"] == "EXTERNAL_CLOUD_CN" and ev["region"] == "CN"
    assert PROMPT_MARKER not in json.dumps(ev) and "sk-test" not in json.dumps(ev)
    assert ns["_CLOUD_WR"].admits == [("cloud:minimax", 3)] and ns["_CLOUD_WR"].releases == ["cloud:minimax"]


def test_u12_live_lane_minimal_context_and_search(ns):
    ns["_state"]["http_response"] = _ok_http("Sunny.")
    ns["_state"]["search_response"] = (200, {"base_resp": {"status_code": 0}, "organic": [
        {"title": "Boston weather", "link": "https://w/1", "snippet": "Sunny 20C", "date": "today"},
        {"title": "x", "link": "https://w/2", "snippet": "s"}]}, {}, None, True)
    p = {"agent_id": "example-chat", "_cloud_lane": "live_auto",
         "messages": [{"role": "system", "content": "MEMORY SNIPPET MUST NOT LEAVE"},
                      {"role": "assistant", "content": "history"},
                      {"role": "user", "content": "weather in Boston right now?"}],
         "tools": [{"type": "function"}]}
    status, resp = ns["_call_minimax"](ROUTES["tiers"]["CLOUD_MINIMAX"], p, "minimax", {"agent_id": "example-chat"})
    assert status == 200
    search_call, chat_call = ns["_http"][-2], ns["_http"][-1]
    assert search_call["url"].endswith("/coding_plan/search") and search_call["body"] == {"q": "weather in Boston right now?"}
    sent = chat_call["body"]
    assert len(sent["messages"]) == 2 and "tools" not in sent
    assert "MEMORY SNIPPET" not in json.dumps(sent) and "history" not in json.dumps(sent)
    assert "Boston weather" in sent["messages"][0]["content"]
    assert sent["messages"][1] == {"role": "user", "content": "weather in Boston right now?"}
    c = resp["choices"][0]["message"]["content"]
    assert "Sources: Boston weather <https://w/1>" in c
    ev = [e for e in ns["_events"] if e["event"] == "cloud_minimax_call"][-1]
    assert ev["web_search_used"] and ev["web_search_results"] == 2 and ev["web_search_status"] == "ok"
    assert ev["query_sha12"] and len(ev["query_sha12"]) == 12 and "Boston" not in json.dumps(ev)


def test_u12_search_failure_continues_without_results(ns):
    ns["_state"]["http_response"] = _ok_http("Dunno.")
    ns["_state"]["search_response"] = None
    p = {"agent_id": "example-chat", "_cloud_lane": "live_auto",
         "messages": [{"role": "user", "content": "weather now"}]}
    status, resp = ns["_call_minimax"](ROUTES["tiers"]["CLOUD_MINIMAX"], p, "minimax", {"agent_id": "example-chat"})
    assert status == 200 and "Sources:" not in resp["choices"][0]["message"]["content"]
    assert any(e["event"] == "cloud_minimax_search_error" for e in ns["_events"])
    ev = [e for e in ns["_events"] if e["event"] == "cloud_minimax_call"][-1]
    assert ev["web_search_status"] == "error" and ev["web_search_results"] == 0


def test_u12_upstream_failures_are_shaped_non_2xx(ns):
    tier = ROUTES["tiers"]["CLOUD_MINIMAX"]
    p = {"agent_id": "example-chat", "_cloud_lane": "explicit", "messages": [{"role": "user", "content": "q"}]}
    ns["_state"]["http_response"] = None                                   # transport failure
    assert ns["_call_minimax"](tier, p, "minimax", {})[0] == 502
    ns["_state"]["http_response"] = (401, {"error": "bad key"}, {}, "HTTP 401", False)
    s, r = ns["_call_minimax"](tier, p, "minimax", {})
    assert s == 401 and r["error"] == "minimax_upstream_error"
    ns["_state"]["http_response"] = (200, {"base_resp": {"status_code": 1004, "status_msg": "auth"},
                                           "choices": []}, {}, None, True)    # 200 with in-band error
    s, r = ns["_call_minimax"](tier, p, "minimax", {})
    assert s == 502 and "auth" in r["detail"]
    ns["_state"]["http_response"] = _ok_http("<think>never finished")
    s, r = ns["_call_minimax"](tier, p, "minimax", {})
    assert (s, r["error"]) == (502, "minimax_empty_after_think")
    assert ns["_CLOUD_WR"].releases.count("cloud:minimax") == 4  # released on every path


def test_u12_client_gone_while_queued_is_499(ns):
    ns["_CLOUD_WR"].admit_result = None
    p = {"agent_id": "example-chat", "_cloud_lane": "explicit", "messages": [{"role": "user", "content": "q"}]}
    s, r = ns["_call_minimax"](ROUTES["tiers"]["CLOUD_MINIMAX"], p, "minimax", {})
    assert s == 499 and r["error"] == "CLIENT_GONE" and ns["_http"] == []


def test_u12_key_missing_at_call_time(ns, monkeypatch):
    monkeypatch.delenv("MINIMAX_CN_API_KEY", raising=False)
    p = {"agent_id": "example-chat", "messages": [{"role": "user", "content": "q"}]}
    s, r = ns["_call_minimax"](ROUTES["tiers"]["CLOUD_MINIMAX"], p, "minimax", {})
    assert (s, r["reason"]) == (503, "provider_key_missing") and ns["_http"] == []


# ---------------------------------------------------------------------------
# U13 _prepend_cloud_lane and semantic name
# ---------------------------------------------------------------------------

def _chain():
    return [("LOCAL_HEAVY", {**ROUTES["tiers"]["LOCAL_HEAVY"], "key": "LOCAL_HEAVY"}),
            ("CLOUD_FREE", {**ROUTES["tiers"]["CLOUD_FREE"], "key": "CLOUD_FREE"}),
            ("LOCAL_MID", {**ROUTES["tiers"]["LOCAL_MID"], "key": "LOCAL_MID"})]


def test_u13_no_lane_chain_identical_object(ns):
    ch = _chain()
    out, ref = ns["_prepend_cloud_lane"](ch, _body(), "example-chat")
    assert out is ch and ref is None


def test_u13_forced_chain_wins(ns):
    ch = [("FORCED", {"provider": "ollama", "model": "m"})]
    out, ref = ns["_prepend_cloud_lane"](ch, _body(lane="explicit"), "example-chat")
    assert out is ch and ref is None


def test_u13_explicit_admitted_puts_minimax_first_local_fallback_only(ns):
    b = _body(lane="explicit")
    out, ref = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert ref is None and [k for k, _ in out] == ["CLOUD_MINIMAX", "LOCAL_HEAVY", "LOCAL_MID"]
    assert out[0][1]["provider"] == "minimax" and out[0][1]["key"] == "CLOUD_MINIMAX"
    assert b["_cloud_provider_key"] == "minimax"


def test_u13_explicit_refused_is_terminal_403_body(ns):
    b = _body("example-memory", lane="explicit")
    out, ref = ns["_prepend_cloud_lane"](_chain(), b, "example-memory")
    assert ref == {"error": "cloud_refused", "reason": "memory_floor", "lane": "explicit",
                   "hint": "helm/cloud is not permitted for this caller; never for memory or embeddings"}
    assert "_cloud_lane" not in b
    ev = [e for e in ns["_events"] if e["event"] == "cloud_refused"][-1]
    assert ev["reason"] == "memory_floor" and PROMPT_MARKER not in json.dumps(ev)


def test_u13_live_refused_keeps_chain_and_logs_skip(ns):
    ch = _chain()
    b = _body("crm-tg", lane="live_auto")
    out, ref = ns["_prepend_cloud_lane"](ch, b, "crm-tg")
    assert out is ch and ref is None and "_cloud_lane" not in b
    ev = [e for e in ns["_events"] if e["event"] == "cloud_lane_skipped"][-1]
    assert ev["reason"] == "blocked_caller"


def test_u13_tier_missing_refuses(ns):
    ns["_routes"]["tiers"].pop("CLOUD_MINIMAX")
    out, ref = ns["_prepend_cloud_lane"](_chain(), _body(lane="explicit"), "example-chat")
    assert ref["reason"] == "tier_not_configured"


def test_u13_semantic_helm_cloud_sets_explicit_lane_and_classification(ns):
    b = {"model": "helm/cloud", "agent_id": "example-chat"}
    assert ns["_apply_semantic_model_chat"](b) is None
    assert b["task_type"] == "synthesis" and b["_cloud_lane"] == "explicit"
    b = {"model": "helm/large"}
    ns["_apply_semantic_model_chat"](b)
    assert "_cloud_lane" not in b


def test_u13_helm_cloud_on_embeddings_is_400(ns):
    concrete, sem, err = ns["_resolve_semantic_model_embed"]("helm/cloud", "example-chat")
    assert concrete is None and err["error"] == "semantic_model_not_embedding"


def test_u13_reserved_keys_cannot_be_forged(ns):
    body = {"agent_id": "a", "_cloud_lane": "explicit", "_cloud_provider_key": "minimax",
            "_id_source": "header", "_never_cloud_raw": False,
            "_cloud_fallback": "none", "_cloud_fallback_source": "caller"}   # HELM-357 (U14j)
    removed = ns["_strip_reserved_grant_keys"](body)
    assert set(removed) == {"_cloud_lane", "_cloud_provider_key", "_id_source", "_never_cloud_raw",
                            "_cloud_fallback", "_cloud_fallback_source"}
    assert body == {"agent_id": "a"}


def test_provider_taxonomy(ns):
    assert ns["_provider_class"]("minimax", "MiniMax-M3") == "EXTERNAL_CLOUD_CN"
    assert "minimax" in ns["_CLOUD_PROVIDERS"]
    assert ns["_extract_usage"]({"usage": {"prompt_tokens": 5, "completion_tokens": 7}}, "minimax") == {
        "prompt": 5, "completion": 7, "estimated": False}


def test_sovereignty_refactor_behaviour_identical(ns):
    blocked = ns["_agent_is_blocked_caller"]
    sov = ns["_agent_is_sovereignty_blocked"]
    for aid in ("crm-tg", "example_crm", "example-memory-x", "vp-ops", "example-cabinet", ""):
        assert blocked(aid) is True and sov(aid) is True
    assert blocked("example-chat-gateway") is True and sov("example-chat-gateway") is False  # (c) never_cloud only
    assert blocked("random-app") is False and sov("random-app") is False


# ---------------------------------------------------------------------------
# HEADER: X-HELM-Agent / X-HELM-Priority
# ---------------------------------------------------------------------------

def test_header_applies_when_body_has_no_identity(ns):
    for path in ("/v1/chat/completions", "/v1/embeddings", "/route", "/api/generate"):
        b = {"model": "x"}
        applied = ns["_apply_identity_headers"](b, {"X-HELM-Agent": "example-chat", "X-HELM-Priority": "3"}, path)
        assert b["agent_id"] == "example-chat" and b["priority"] == 3 and b["_id_source"] == "header"
        assert applied == {"agent_id": "example-chat", "priority": 3}
        assert ns["identify"](b, "fallback")["id_source"] == "header"


def test_header_never_overrides_body(ns):
    b = {"agent_id": "tenant", "priority": 2}
    ns["_apply_identity_headers"](b, {"x-helm-agent": "example-chat", "x-helm-priority": "7"}, "/v1/chat/completions")
    assert b["agent_id"] == "tenant" and b["priority"] == 2 and "_id_source" not in b
    b = {"user": "example-memory"}
    ns["_apply_identity_headers"](b, {"X-HELM-Agent": "example-chat"}, "/v1/chat/completions")
    assert "agent_id" not in b
    assert ns["identify"](b, "f")["id_source"] == "user"


def test_header_validation_and_paths(ns):
    b = {}
    ns["_apply_identity_headers"](b, {"X-HELM-Agent": "bad id\n", "X-HELM-Priority": "9"}, "/v1/chat/completions")
    assert "agent_id" not in b and "priority" not in b
    ev = [e for e in ns["_events"] if e["event"] == "identity_header"][-1]
    assert "agent_header_rejected" in ev and ev["priority_header_rejected"] == "9"
    b = {}
    ns["_apply_identity_headers"](b, {"X-HELM-Agent": "example-chat"}, "/isolation/activate")
    assert b == {}                                          # not an LLM path
    assert ns["_apply_identity_headers"]({}, {}, "/route") is None   # no headers: no log, no change


def test_header_case_insensitive_dict_and_message(ns):
    class Msg:
        def __init__(self, d): self.d = {k.lower(): v for k, v in d.items()}
        def get(self, k): return self.d.get(k.lower())
    b = {}
    ns["_apply_identity_headers"](b, Msg({"X-HeLm-AgEnt": "example-chat"}), "/api/embed")
    assert b["agent_id"] == "example-chat"


def test_live_route_header_sets_body_flag_on_chat_paths_only(ns):
    for path in ("/v1/chat/completions", "/api/chat", "/route", "/api/generate"):
        b = {"model": "x"}
        applied = ns["_apply_identity_headers"](b, {"X-HELM-Live-Route": "auto"}, path)
        assert b["live_route"] == "auto" and applied == {"live_route": "auto"}, path
    for path in ("/v1/embeddings", "/api/embed", "/v1/rerank", "/v1/classify"):
        b = {"model": "x"}
        assert ns["_apply_identity_headers"](b, {"X-HELM-Live-Route": "auto"}, path) is None
        assert "live_route" not in b, path
    # case-insensitive value, header name via dict fallback
    b = {}
    ns["_apply_identity_headers"](b, {"x-helm-live-route": " AUTO "}, "/v1/chat/completions")
    assert b["live_route"] == "auto"


def test_live_route_header_never_overrides_body_and_rejects_other_values(ns):
    b = {"live_route": "off"}
    applied = ns["_apply_identity_headers"](b, {"X-HELM-Live-Route": "auto"}, "/v1/chat/completions")
    assert b["live_route"] == "off" and applied == {"live_route_header_ignored": "body_has_live_route"}
    b = {}
    applied = ns["_apply_identity_headers"](b, {"X-HELM-Live-Route": "yes-please"}, "/v1/chat/completions")
    assert "live_route" not in b and applied == {"live_route_header_rejected": "yes-please"}
    ev = [e for e in ns["_events"] if e["event"] == "identity_header"][-1]
    assert ev["live_route_header_rejected"] == "yes-please"


def test_live_route_header_feeds_the_detector_end_to_end(ns):
    # header -> body flag -> _live_route_apply: matched live text takes the lane,
    # a normal question stays local, and the flag never survives to a provider.
    b = {"messages": [{"role": "user", "content": "what is the weather in Boston right now"}]}
    ns["_apply_identity_headers"](b, {"X-HELM-Agent": "example-chat", "X-HELM-Priority": "3",
                                      "X-HELM-Live-Route": "auto"}, "/v1/chat/completions")
    ns["_live_route_apply"](b)
    assert b.get("_cloud_lane") == "live_auto" and "live_route" not in b
    assert b["agent_id"] == "example-chat" and b["priority"] == 3
    b = {"messages": [{"role": "user", "content": "what is 2+2?"}]}
    ns["_apply_identity_headers"](b, {"X-HELM-Live-Route": "auto"}, "/v1/chat/completions")
    ns["_live_route_apply"](b)
    assert "_cloud_lane" not in b and "live_route" not in b


# ---------------------------------------------------------------------------
# HELM-202: OpenAI-spec tool_calls
# ---------------------------------------------------------------------------

def test_helm202_ollama_tool_calls_become_openai_spec(ns):
    ollama = {"model": "m", "done": True, "done_reason": "stop",
              "message": {"role": "assistant", "content": "",
                          "tool_calls": [{"function": {"name": "read_file",
                                                       "arguments": {"path": "/x", "n": 2, "ü": "ñ"}}}]}}
    out = ns["_translate_response"](ollama, "ollama", "openai", "m")
    tc = out["choices"][0]["message"]["tool_calls"][0]
    assert tc["type"] == "function" and tc["id"].startswith("call_") and len(tc["id"]) == 29
    assert isinstance(tc["function"]["arguments"], str)
    assert json.loads(tc["function"]["arguments"]) == {"path": "/x", "n": 2, "ü": "ñ"}
    assert "ñ" in tc["function"]["arguments"]          # ensure_ascii=False
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    # the Ollama response object is not mutated
    assert isinstance(ollama["message"]["tool_calls"][0]["function"]["arguments"], dict)


def test_helm202_string_arguments_and_ids_preserved(ns):
    msg = {"role": "assistant", "content": None,
           "tool_calls": [{"id": "call_abc", "type": "function",
                           "function": {"name": "f", "arguments": "{\"a\":1}"}}, "junk"]}
    out = ns["_openai_tool_calls"](msg)
    assert out["tool_calls"] == [{"id": "call_abc", "type": "function",
                                  "function": {"name": "f", "arguments": "{\"a\":1}"}}]
    assert ns["_openai_tool_calls"]({"role": "assistant", "content": "hi"}) == {"role": "assistant", "content": "hi"}
    assert ns["_openai_tool_calls"]("x") == "x"
    out = ns["_openai_tool_calls"]({"tool_calls": [{"function": {"name": "f"}}]})
    assert out["tool_calls"][0]["function"]["arguments"] == "{}"


def test_helm202_plain_text_turn_unchanged(ns):
    ollama = {"model": "m", "done": True, "done_reason": "stop",
              "message": {"role": "assistant", "content": "hello"}}
    out = ns["_translate_response"](ollama, "ollama", "openai", "m")
    assert out["choices"][0]["message"] == {"role": "assistant", "content": "hello"}
    assert out["choices"][0]["finish_reason"] == "stop"


def test_helm202_inverse_openai_history_to_ollama_objects(ns):
    body = {"model": "m", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{\"a\": 1}"}},
            {"id": "c2", "type": "function", "function": {"name": "g", "arguments": "not json"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"}]}
    out = ns["_ollama_tool_calls_in"](body)
    calls = out["messages"][1]["tool_calls"]
    assert calls[0]["function"]["arguments"] == {"a": 1}
    assert calls[1]["function"]["arguments"] == "not json"
    assert body["messages"][1]["tool_calls"][0]["function"]["arguments"] == "{\"a\": 1}"  # caller untouched
    assert out["messages"][0] is body["messages"][0] and out["messages"][2] is body["messages"][2]
    same = {"messages": [{"role": "user", "content": "q"}]}
    assert ns["_ollama_tool_calls_in"](same) is same


def test_helm201_openai_to_ollama_carries_provenance(ns):
    oa = {"model": "MiniMax-M3", "choices": [{"message": {"role": "assistant", "content": "x"}, "finish_reason": "stop"}],
          "helm_provenance": {"provider": "minimax", "region": "CN"},
          "_meta": {"headers": {"X-Helm-Provider-Region": "CN"}}}
    out = ns["_translate_response"](oa, "openai", "ollama", "MiniMax-M3")
    assert out["_helm"]["provenance"]["region"] == "CN" and out["_meta"]["headers"]["X-Helm-Provider-Region"] == "CN"
    plain = ns["_translate_response"]({"choices": [{"message": {"role": "assistant", "content": "x"}}]},
                                      "openai", "ollama", "m")
    assert "provenance" not in plain["_helm"] and "_meta" not in plain


# ---------------------------------------------------------------------------
# decision 20261006: memory reserve in the thermal gate. decision 20261008 (HELM-216): the
# reserve applies in RED ONLY; GREEN/YELLOW/ORANGE have no reserve.
# ---------------------------------------------------------------------------

def _gate(ns, state, limit, reserve=1, low=None):
    g = ns["ThermalGate"]()
    g.configure(state, limit, low, 5, 80.0, memory_reserve=reserve)
    return g


def _acquire_async(g, prio, memory=False):
    result = {}
    th = threading.Thread(target=lambda: result.update(r=g.acquire(prio, memory=memory)), daemon=True)
    th.start()
    return th, result


def test_red_admits_exactly_one_memory_caller_nobody_else(ns):
    g = _gate(ns, "RED", 0)
    tok, info = g.acquire(1, memory=True)             # immediate
    assert tok is not None and g.snapshot()["inflight_memory"] == 1
    th_mem2, r_mem2 = _acquire_async(g, 1, memory=True)
    th_p1, r_p1 = _acquire_async(g, 1, memory=False)
    time.sleep(0.3)
    assert "r" not in r_mem2 and "r" not in r_p1 and g.snapshot()["queued"] == 2
    g.release(tok)
    th_mem2.join(timeout=3)
    assert r_mem2["r"][0] is not None                 # the reserve passes to the next memory waiter
    time.sleep(0.2)
    assert "r" not in r_p1                            # non-memory still waits in RED
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1)
    th_p1.join(timeout=3)
    assert r_p1["r"][0] is not None
    g.release(r_mem2["r"][0]); g.release(r_p1["r"][0])
    assert g.snapshot()["inflight"] == 0 and g.snapshot()["inflight_memory"] == 0


def test_green_has_no_reserve_memory_competes_but_ranks_first(ns):
    """HELM-216 (decision 20261008): in GREEN the reserve is 0 — non-memory may take ALL
    4 slots and a memory caller waits like anyone else; when a slot frees, the
    memory waiter wins by rank (0) over a non-memory waiter queued earlier.
    Replaces test_green_reserve_keeps_one_slot_for_memory (reserve-in-every-zone,
    decision 20261006)."""
    g = _gate(ns, "GREEN", 4)
    toks = [g.acquire(3)[0] for _ in range(4)]       # non-memory takes the whole limit
    assert all(toks) and g.snapshot()["inflight"] == 4
    assert g.snapshot()["memory_reserve"] == 1 and g.snapshot()["memory_reserve_effective"] == 0
    th_app, r_app = _acquire_async(g, 3)              # queued first
    time.sleep(0.1)
    th_mem, r_mem = _acquire_async(g, 2, memory=True) # queued second, but rank 0
    time.sleep(0.2)
    assert "r" not in r_app and "r" not in r_mem and g.snapshot()["queued"] == 2
    g.release(toks[0])
    th_mem.join(timeout=3)
    assert r_mem["r"][0] is not None                  # memory first by rank, not by reserve
    time.sleep(0.2)
    assert "r" not in r_app and g.snapshot()["inflight"] == 4
    g.release(toks[1])
    th_app.join(timeout=3)
    assert r_app["r"][0] is not None
    for t in toks[2:] + [r_mem["r"][0], r_app["r"][0]]:
        g.release(t)
    assert g.snapshot()["inflight"] == 0 and g.snapshot()["inflight_memory"] == 0


def test_memory_beyond_reserve_competes_for_shared_slots(ns):
    g = _gate(ns, "ORANGE", 2)
    m1 = g.acquire(2, memory=True)[0]
    m2 = g.acquire(2, memory=True)[0]                 # 1 reserved + 1 shared
    assert m1 and m2 and g.snapshot()["inflight"] == 2
    th, r = _acquire_async(g, 2, memory=True)
    time.sleep(0.2)
    assert "r" not in r                               # ORANGE total is 2
    g.release(m1); th.join(timeout=3)
    assert r["r"][0] is not None
    g.release(m2); g.release(r["r"][0])


def test_reserve_zero_is_legacy_behaviour(ns):
    g = _gate(ns, "YELLOW", 3, reserve=0)
    toks = [g.acquire(3)[0] for _ in range(3)]
    assert all(toks) and g.snapshot()["memory_reserve"] == 0
    th, r = _acquire_async(g, 1, memory=True)
    time.sleep(0.2)
    assert "r" not in r                               # no reserve: memory waits like before
    g.release(toks[0]); th.join(timeout=3)
    assert r["r"][0] is not None
    for t in toks[1:] + [r["r"][0]]:
        g.release(t)


def test_configure_without_reserve_keeps_current_value(ns):
    g = ns["ThermalGate"]()
    assert g.memory_reserve == 0                      # class default = legacy
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=2)
    g.configure("YELLOW", 3, None, 5, 85.0)            # five positional args (old call shape)
    assert g.memory_reserve == 2 and g.state == "YELLOW"


# ---------------------------------------------------------------------------
# HELM-208 (20261007): Example-Team identity in ANY form never reaches the MiniMax lane,
# even with X-HELM-Live-Route: auto / body live_route: auto, and even when the
# helm-routes.yaml abliterated_only list or the census cloud_policy row is missing.
# Regression for the 20261007 04:21/04:24Z example-chat -> MiniMax-M3 calls.
# ---------------------------------------------------------------------------

TEAM_IDS = ("example-cabinet-chat:president", "example-cabinet-chat:vp-finance", "Example-Cabinet-Example-Chat",
               "example-dispatcher:vp-risk", "crm-example-dispatcher:president", "example-cabinet:anything")


def _weather_body(agent=None, **kw):
    b = {"model": "huihui-e2b-131k",
         "messages": [{"role": "user", "content": PROMPT_MARKER + " what is the weather in Boston right now"}]}
    if agent is not None:
        b["agent_id"] = agent
    b.update(kw)
    return b


def test_h208_team_tokens_block_in_code_without_routes_or_census(ns):
    """The guard holds with abliterated_only EMPTY and no cloud_policy row (config lost)."""
    ns["_routes"]["abliterated_only"] = {"agent_substrings": []}
    ns["_priorities"]["cloud_policy"] = {}
    for aid in TEAM_IDS:
        assert ns["_agent_is_sovereignty_blocked"](aid) is True, aid
        ok, reason, _ = ns["_minimax_gate"](_weather_body(aid, live_route="auto"), _ids(aid), ("huihui-e2b-131k",))
        assert (ok, reason) == (False, "blocked_caller"), aid
    # non-Example-Team Example-Chat identities are untouched
    for aid in ("example-chat", "example-chat-test", "example-chat", "random-app"):
        assert ns["_agent_is_sovereignty_blocked"](aid) is False, aid


def test_h208_live_route_header_ignored_for_team_identity_header(ns):
    """Header-named Example-Team caller + X-HELM-Live-Route: auto -> live_route NOT set, logged."""
    for aid in ("example-cabinet-chat:president", "example-cabinet-chat:vp-example"):
        b = _weather_body()
        applied = ns["_apply_identity_headers"](
            b, {"X-HELM-Agent": aid, "X-HELM-Priority": "3", "X-HELM-Live-Route": "auto"}, "/v1/chat/completions")
        assert b["agent_id"] == aid and b["priority"] == 3 and b["_id_source"] == "header"
        assert "live_route" not in b
        assert applied == {"agent_id": aid, "priority": 3, "live_route_header_ignored": "blocked_caller"}
        ns["_live_route_apply"](b)                      # no-op: nothing to opt in
        assert "_cloud_lane" not in b
    # the same header set for example-chat still opts in (Example-Chat-9 behaviour kept)
    b = _weather_body()
    applied = ns["_apply_identity_headers"](
        b, {"X-HELM-Agent": "example-chat", "X-HELM-Priority": "3", "X-HELM-Live-Route": "auto"}, "/v1/chat/completions")
    assert applied == {"agent_id": "example-chat", "priority": 3, "live_route": "auto"}
    ns["_live_route_apply"](b)
    assert b["_cloud_lane"] == "live_auto"


def test_h208_live_route_header_ignored_for_team_identity_in_body(ns):
    """Example-Team identity in the body (agent_id, user or app_id) + live-route header -> ignored."""
    for key in ("agent_id", "user", "app_id"):
        b = _weather_body(**{key: "example-cabinet-chat:vp-sales"})
        applied = ns["_apply_identity_headers"](b, {"X-HELM-Live-Route": "auto"}, "/v1/chat/completions")
        assert "live_route" not in b, key
        assert applied == {"live_route_header_ignored": "blocked_caller"}, key


def test_h208_body_live_route_auto_refused_for_team_and_logged(ns):
    """Body form live_route:"auto" from an example-team identity: flag popped, no lane, logged refused."""
    for key in ("agent_id", "user", "app_id"):
        b = _weather_body(live_route="auto", **{key: "example-dispatcher:vp-finance"})
        ns["_live_route_apply"](b)
        assert "live_route" not in b and "_cloud_lane" not in b, key
        ev = [e for e in ns["_events"] if e["event"] == "live_route_detect"][-1]
        assert ev["refused"] == "blocked_caller" and ev["matched"] is False, key
        assert PROMPT_MARKER not in json.dumps(ev)


def test_h208_end_to_end_team_lane_never_prepended(ns):
    """Even with the lane forced onto the body, _prepend_cloud_lane keeps the local chain."""
    chain = [("LOCAL_MID", {**ns["_routes"]["tiers"]["LOCAL_MID"], "key": "LOCAL_MID"})]
    b = _weather_body("example-cabinet-chat:president", _cloud_lane="live_auto")
    out, refusal = ns["_prepend_cloud_lane"](chain, b, "example-cabinet-chat:president")
    assert out == chain and refusal is None and "_cloud_lane" not in b and "_cloud_provider_key" not in b
    ev = [e for e in ns["_events"] if e["event"] == "cloud_lane_skipped"][-1]
    assert ev["reason"] == "blocked_caller"
    # explicit helm/cloud from an example-team identity is a terminal 403
    b = _weather_body("example-cabinet-chat:president", _cloud_lane="explicit", model="helm/cloud")
    out, refusal = ns["_prepend_cloud_lane"](chain, b, "example-cabinet-chat:president")
    assert out == chain and refusal["error"] == "cloud_refused" and refusal["reason"] == "blocked_caller"


def test_h208_any_identity_blocked_skips_empty_and_fallback_labels(ns):
    assert ns["_any_identity_blocked"]({}) is False
    assert ns["_any_identity_blocked"]({"agent_id": "", "user": None}) is False
    assert ns["_any_identity_blocked"]({"agent_id": "example-chat"}) is False
    assert ns["_any_identity_blocked"]({"agent_id": "example-chat", "app_id": "example-cabinet-chat"}) is True
    assert ns["_any_identity_blocked"]("not-a-dict") is False


# ---------------------------------------------------------------------------
# HELM-357: cloud-only answers (no local fallback for helm/cloud + web_search)
# U14 chain shaping, U15 reason codes, U16 terminal shape, U17 validation, U18 log fields
# ---------------------------------------------------------------------------

def _fb_events(ns, name):
    return [e for e in ns["_events"] if e["event"] == name]


def test_u14a_explicit_web_search_is_cloud_only(ns):
    b = _body(lane="explicit", web_search=True)
    out, ref = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert ref is None and [k for k, _ in out] == ["CLOUD_MINIMAX"]
    assert (b["_cloud_fallback"], b["_cloud_fallback_source"]) == ("none", "web_search_rule")
    ev = _fb_events(ns, "cloud_fallback_disabled")
    assert len(ev) == 1 and ev[0]["local_tiers_dropped"] == ["LOCAL_HEAVY", "LOCAL_MID"]
    assert ev[0]["source"] == "web_search_rule" and PROMPT_MARKER not in json.dumps(ev[0])


def test_u14b_explicit_without_web_search_keeps_local(ns):
    b = _body(lane="explicit")
    out, _ = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert [k for k, _ in out] == ["CLOUD_MINIMAX", "LOCAL_HEAVY", "LOCAL_MID"]
    assert (b["_cloud_fallback"], b["_cloud_fallback_source"]) == ("local", "default")
    assert not _fb_events(ns, "cloud_fallback_disabled")


def test_u14c_caller_local_overrides_rule(ns):
    b = _body(lane="explicit", web_search=True, cloud_fallback="local")
    out, _ = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert [k for k, _ in out] == ["CLOUD_MINIMAX", "LOCAL_HEAVY", "LOCAL_MID"]
    assert b["_cloud_fallback_source"] == "caller" and "cloud_fallback" not in b


def test_u14d_caller_none_without_web_search(ns):
    b = _body(lane="explicit", cloud_fallback="none")
    out, _ = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert [k for k, _ in out] == ["CLOUD_MINIMAX"] and b["_cloud_fallback_source"] == "caller"


def test_u14e_live_lane_always_local(ns):
    b = _body(lane="live_auto", web_search=True, cloud_fallback="none")
    out, _ = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert [k for k, _ in out] == ["CLOUD_MINIMAX", "LOCAL_HEAVY", "LOCAL_MID"]
    assert (b["_cloud_fallback"], b["_cloud_fallback_source"]) == ("local", "live_lane")


def test_u14f_kill_switch_conf_and_env(ns, monkeypatch):
    ns["_conf"]["HELM_CLOUD_WEB_SEARCH_NO_FALLBACK"] = "false"
    b = _body(lane="explicit", web_search=True)
    out, _ = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
    assert [k for k, _ in out] == ["CLOUD_MINIMAX", "LOCAL_HEAVY", "LOCAL_MID"]
    assert b["_cloud_fallback_source"] == "kill_switch"
    monkeypatch.setenv("HELM_CLOUD_WEB_SEARCH_NO_FALLBACK", "true")      # env beats conf
    b2 = _body(lane="explicit", web_search=True)
    out2, _ = ns["_prepend_cloud_lane"](_chain(), b2, "example-chat")
    assert [k for k, _ in out2] == ["CLOUD_MINIMAX"] and b2["_cloud_fallback_source"] == "web_search_rule"


def test_u14g_web_search_must_be_boolean_true(ns):
    for ws in ("true", 1, "yes"):
        b = _body(lane="explicit", web_search=ws)
        out, _ = ns["_prepend_cloud_lane"](_chain(), b, "example-chat")
        assert len(out) == 3 and b["_cloud_fallback_source"] == "default"


def test_u14h_refused_explicit_lane_unchanged(ns):
    b = _body("example-memory", lane="explicit", cloud_fallback="none", web_search=True)
    out, ref = ns["_prepend_cloud_lane"](_chain(), b, "example-memory")
    assert ref == {"error": "cloud_refused", "reason": "memory_floor", "lane": "explicit",
                   "hint": "helm/cloud is not permitted for this caller; never for memory or embeddings"}
    assert "_cloud_fallback" not in b


def test_u14i_forced_chain_gets_no_markers(ns):
    ch = [("FORCED", {"provider": "ollama", "model": "m"})]
    b = _body(lane="explicit", web_search=True)
    out, ref = ns["_prepend_cloud_lane"](ch, b, "example-chat")
    assert out is ch and ref is None and "_cloud_fallback" not in b


def test_u14k_cloud_fallback_never_goes_upstream(ns):
    assert "cloud_fallback" in ns["_UPSTREAM_INTERNAL_KEYS"]


_TIER = ROUTES["tiers"]["CLOUD_MINIMAX"]


def _p357():
    return {"agent_id": "example-chat", "_cloud_lane": "explicit", "web_search": True,
            "messages": [{"role": "user", "content": "q"}]}


def test_u15a_rate_limited_with_retry_after(ns):
    ns["_state"]["http_response"] = (429, {"error": "rl"}, {"Retry-After": "30"}, "HTTP 429", False)
    s, r = ns["_call_minimax"](_TIER, _p357(), "minimax", {})
    assert (s, r["error"], r["reason"], r["retry_after_s"]) == (429, "minimax_upstream_error", "rate_limited", 30)
    ev = [e for e in _fb_events(ns, "cloud_minimax_call") if e["ok"] is False][-1]
    assert ev["reason"] == "rate_limited" and ev["retry_after_s"] == 30


def test_u15b_retry_after_absent_or_non_numeric(ns):
    for hdr in ({}, {"Retry-After": "Wed, 21 Oct"}):
        ns["_state"]["http_response"] = (429, {"error": "rl"}, hdr, "HTTP 429", False)
        s, r = ns["_call_minimax"](_TIER, _p357(), "minimax", {})
        assert r["reason"] == "rate_limited" and r["retry_after_s"] is None


def test_u15c_upstream_reason_codes(ns):
    ns["_state"]["http_response"] = (529, {"error": "ov"}, {}, "HTTP 529", False)
    assert ns["_call_minimax"](_TIER, _p357(), "minimax", {})[1]["reason"] == "overloaded"
    ns["_state"]["http_response"] = None                                  # transport failure
    s, r = ns["_call_minimax"](_TIER, _p357(), "minimax", {})
    assert s == 502 and r["reason"] == "provider_unreachable"
    ns["_state"]["http_response"] = (502, {"error": "minimax_unreachable: x"}, {},
                                     "The read operation timed out", False)
    assert ns["_call_minimax"](_TIER, _p357(), "minimax", {})[1]["reason"] == "timeout"
    ns["_state"]["http_response"] = (401, {"error": "bad key"}, {}, "HTTP 401", False)
    s, r = ns["_call_minimax"](_TIER, _p357(), "minimax", {})
    assert s == 401 and r["reason"] == "upstream_error"                   # passthrough preserved


def test_u15d_thinking_exhausted_carries_token_fields(ns):
    resp = _resp("<think>never finished")
    resp["usage"] = {"prompt_tokens": 9, "completion_tokens": 4096,
                     "completion_tokens_details": {"reasoning_tokens": 4095}}
    ns["_state"]["http_response"] = (200, resp, {}, None, True)
    s, r = ns["_call_minimax"](_TIER, _p357(), "minimax", {})
    assert (s, r["error"], r["reason"]) == (502, "minimax_empty_after_think", "thinking_exhausted")
    assert (r["completion_tokens"], r["reasoning_tokens"], r["max_tokens"]) == (4096, 4095, 4096)
    assert "finish_reason" in r and r["upstream_status"] == 200


def test_u15e_every_path_releases_cloud_wr(ns):
    for resp in ((429, {"error": "rl"}, {}, "HTTP 429", False), None, _ok_http("<think>x")):
        ns["_state"]["http_response"] = resp
        ns["_call_minimax"](_TIER, _p357(), "minimax", {})
    assert ns["_CLOUD_WR"].releases.count("cloud:minimax") == 3
    assert len(ns["_CLOUD_WR"].admits) == 3


def _cloud_only_body(**kw):
    return {"agent_id": "example-graph", "app_id": "ipg", "priority": 5, "_cloud_lane": "explicit",
            "_cloud_fallback": "none", "_cloud_fallback_source": "web_search_rule", **kw}


def test_u16a_terminal_shape_is_noop_when_not_applicable(ns):
    sh = ns["_cloud_terminal_shape"]
    resp = {"error": "minimax_upstream_error", "reason": "rate_limited"}
    for args in ((502, resp, _cloud_only_body(_cloud_fallback="local"), "CLOUD_MINIMAX"),
                 (502, resp, _cloud_only_body(), "LOCAL_HEAVY"),
                 (200, {"choices": []}, _cloud_only_body(), "CLOUD_MINIMAX"),
                 (499, {"error": "CLIENT_GONE"}, _cloud_only_body(), "CLOUD_MINIMAX"),
                 (502, resp, {"agent_id": "x"}, "CLOUD_MINIMAX")):
        st, rs = sh(*args, "tid")
        assert st is args[0] and rs is args[1]
    assert not _fb_events(ns, "cloud_not_served")


@pytest.mark.parametrize("reason,http", [("thinking_exhausted", 502), ("rate_limited", 429),
                                         ("timeout", 504), ("overloaded", 503),
                                         ("upstream_error", 502), ("provider_unreachable", 502)])
def test_u16b_terminal_shape_per_reason(ns, reason, http):
    resp = {"error": "minimax_upstream_error", "reason": reason, "upstream_status": 599,
            "detail": "d" * 300, "retry_after_s": 12, "completion_tokens": 4096,
            "reasoning_tokens": 4095, "max_tokens": 4096, "finish_reason": "length"}
    st, out = ns["_cloud_terminal_shape"](500, resp, _cloud_only_body(), "CLOUD_MINIMAX", "tid-1",
                                          time.time() - 2)
    assert st == http
    assert (out["error"], out["reason"], out["tier"], out["provider"]) == (
        "cloud_not_served", reason, "CLOUD_MINIMAX", "minimax")
    assert out["provider_class"] == "EXTERNAL_CLOUD_CN" and out["lane"] == "explicit"
    assert (out["fallback"], out["fallback_source"], out["task_id"]) == ("none", "web_search_rule", "tid-1")
    assert out["upstream_error"] == "minimax_upstream_error" and out["upstream_status"] == 599
    assert len(out["detail"]) == 200 and "hint" in out
    h = out["_meta"]["headers"]
    assert h["X-Helm-Cloud-Fallback"] == "none" and h["X-Helm-Cloud-Reason"] == reason
    assert h["X-Helm-Provider-Region"] == "CN"
    assert ("Retry-After" in h) == (reason == "rate_limited")
    assert ("retry_after_s" in out) == (reason == "rate_limited")
    assert ("reasoning_tokens" in out) == (reason == "thinking_exhausted")
    ev = _fb_events(ns, "cloud_not_served")
    assert len(ev) == 1 and ev[0]["reason"] == reason and ev[0]["status"] == http
    assert ev[0]["agent_id"] == "example-graph" and ev[0]["latency_ms"] >= 2000
    assert ns["_METRICS"]["cloud_not_served_by_reason"] == {reason: 1}


def test_u16d_dispatch_level_refusals_pass_through_unshaped(ns):
    """review F-1: a refusal raised in dispatch() before _call_minimax ran (spark-only, /panic,
    a gate re-check) never left the box; it keeps its own error name/status and gets no CN provenance."""
    sh = ns["_cloud_terminal_shape"]
    for resp in ({"error": "spark_only_mode", "provider": "minimax", "provider_class": "EXTERNAL_CLOUD_CN"},
                 {"error": "outbound_gate_closed", "provider": "minimax"},
                 {"error": "cloud_refused", "reason": "isolation_off", "provider": "minimax"},
                 {"error": "cloud_requires_human_escape"}):
        st, out = sh(503, resp, _cloud_only_body(), "CLOUD_MINIMAX", "t", time.time())
        assert st == 503 and out is resp and "fallback" not in out
    assert not _fb_events(ns, "cloud_not_served")
    assert not ns["_METRICS"].get("cloud_not_served_by_reason")


def test_u16c_key_missing_stays_cloud_refused_but_is_counted(ns):
    resp = {"error": "cloud_refused", "reason": "provider_key_missing", "provider": "minimax"}
    st, out = ns["_cloud_terminal_shape"](503, resp, _cloud_only_body(), "CLOUD_MINIMAX", "t")
    assert st == 503 and out["error"] == "cloud_refused" and out["fallback"] == "none"
    assert out["reason"] == "provider_key_missing"
    ev = _fb_events(ns, "cloud_not_served")
    assert len(ev) == 1 and ev[0]["reason"] == "provider_key_missing"
    assert ns["_METRICS"]["cloud_not_served_by_reason"] == {"provider_key_missing": 1}


def test_u17_validate_route_body_cloud_fallback(ns):
    v = ns["_validate_route_body"]
    assert not [x for x in v({"cloud_fallback": "none"}) if "cloud_fallback" in x]
    assert not [x for x in v({"cloud_fallback": "local"}) if "cloud_fallback" in x]
    assert not [x for x in v({}) if "cloud_fallback" in x]
    bad = [x for x in v({"cloud_fallback": "maybe"}) if "cloud_fallback" in x]
    assert len(bad) == 1 and "maybe" in bad[0]
    assert [x for x in v({"cloud_fallback": 1}) if "cloud_fallback" in x]


def test_u18_cloud_fallback_fields(ns):
    f = ns["_cloud_fallback_fields"]
    assert f({}) == {} and f({"_cloud_fallback": "bogus"}) == {}
    assert f({"_cloud_fallback": "none", "_cloud_fallback_source": "web_search_rule"}) == {
        "cloud_fallback": "none", "cloud_fallback_source": "web_search_rule"}
