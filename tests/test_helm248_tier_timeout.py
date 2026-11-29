"""HELM-248 (v2.22): the Ollama call timeout comes from the TIER SPEC, not the model name.

Defect: _lane_timeout(model) chose 120 s vs 300 s by model-name substrings. LOCAL_EXTRACT
(gemma-4-26B, 131k ctx, HELM-242) matched none -> 120 s; once HELM-240 passed max_tokens 8192,
long-thread extractions ran past 120 s and the 20261015 TWF run lost 24/30 threads
(31 x 502 `ollama_unreachable: timed out` at exactly 120 s in route.jsonl).

Fix: _tier_timeout_s(tier_spec, model): tier `timeout_s` -> `context_window >= 131072` is
heavy -> legacy name rules (unchanged). dispatch() passes it to _call_ollama(timeout_s=...);
absent, _call_ollama keeps the legacy per-name lookup. The timeout the call ran under is
logged on the route event (`ollama_timeout_s`) and on the 502 body.

Harness: AST-extract the helpers + _call_ollama and exec them with stubs (precedent:
test_helm229_memfit.py).
"""
from __future__ import annotations

import ast
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parent.parent
_SRC = _REPO / "helm-proxy-v2.py"
_ROUTES = _REPO / "config" / "helm-routes.yaml.example"  # HELM-320: the shipped template

_WANTED_FUNCS = {
    "_lane_timeout", "_lane_timeout_heavy", "_lane_timeout_fast", "_tier_timeout_s",
    "_ollama_timeout_fields", "_call_ollama", "_memfit_is_timeout",
}
_WANTED_CONSTS = {"_LANE_TIMEOUT_HEAVY_NAME_HINTS", "_TIER_TIMEOUT_HEAVY_CTX", "_WR_PAYLOAD_KEYS",
                  "_MEMFIT_LOAD_TIMEOUT_ERROR", "_MEMFIT_LOAD_TIMEOUT_ERROR_ID"}

GEMMA = "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:Q8_0"
HEAVY = "huihui_ai/Qwen3.6-abliterated:35b"
TINY = "huihui-e2b-16k"


def _ver(text: str) -> tuple:
    """HELM-343 3.4.3: VERSION is dotted (3.4.3); float() broke on the third component from 3.4.1 on."""
    return tuple(int(x) for x in text.strip().split("."))

def _load_namespace(conf=None):
    src = _SRC.read_text()
    tree = ast.parse(src)
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    missing = _WANTED_FUNCS - got
    assert not missing, f"missing from {_SRC}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events, bad = [], []

    def _conf_bad_value(key, val, default, exc):
        bad.append((key, val, type(exc).__name__))
        return default

    class _Lock:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    ns = {
        "__name__": "helm248_test_ns",
        "time": time, "threading": threading, "json": json, "socket": socket, "urllib": urllib,
        "datetime": datetime, "timezone": timezone,
        "_conf": dict(conf or {"OLLAMA_HOST": "127.0.0.1", "OLLAMA_PORT": "11434"}),
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": _conf_bad_value,
        "_ollama_tool_calls_in": lambda b: b,
        "_record_ollama_outcome": lambda s: None,
        "_record_call_latency": lambda ms: None,
        "identify": lambda body, fb: {"agent_id": body.get("agent_id") or fb},
        "_MEMFIT_LOCK": _Lock(), "_MEMFIT_STATE": {"load_timeouts_total": 0},
    }
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent (test_helm229)
    ns["_events"], ns["_bad"] = events, bad
    return ns


@pytest.fixture
def ns():
    return _load_namespace()


# ------------------------------------------------------------------ resolver order --

def test_tier_timeout_s_wins_over_everything(ns):
    spec = {"key": "LOCAL_EXTRACT", "model": GEMMA, "context_window": 131072, "timeout_s": 900}
    assert ns["_tier_timeout_s"](spec, GEMMA) == 900
    # explicit timeout_s beats the name rule too (a heavy-named model with a short tier timeout)
    assert ns["_tier_timeout_s"]({"model": HEAVY, "timeout_s": 45}, HEAVY) == 45
    assert ns["_bad"] == []


def test_timeout_s_accepts_numeric_string_from_yaml(ns):
    assert ns["_tier_timeout_s"]({"timeout_s": "600"}, TINY) == 600


@pytest.mark.parametrize("raw", ["abc", 0, -5, "", True, 1.5e400, None])
def test_malformed_timeout_s_is_logged_and_ignored(raw):
    ns = _load_namespace()
    spec = {"key": "LOCAL_EXTRACT", "model": GEMMA, "context_window": 131072, "timeout_s": raw}
    got = ns["_tier_timeout_s"](spec, GEMMA)
    if raw is None:
        assert ns["_bad"] == []          # absent key is not a fault
    else:
        assert ns["_bad"] and ns["_bad"][0][0] == "tier.LOCAL_EXTRACT.timeout_s"
    assert got == 300                    # fell through to the context_window rule


def test_context_window_131k_is_heavy_without_a_name_hint(ns):
    # THE DEFECT: gemma matches no name hint -> 120 s by the legacy rule ...
    assert ns["_lane_timeout"](GEMMA) == 120
    # ... but its tier declares 131k context, so the resolver says heavy.
    assert ns["_tier_timeout_s"]({"model": GEMMA, "context_window": 131072}, GEMMA) == 300
    assert ns["_tier_timeout_s"]({"model": GEMMA, "context_window": "131072"}, GEMMA) == 300
    assert ns["_tier_timeout_s"]({"model": GEMMA, "context_window": 262144}, GEMMA) == 300


def test_below_131k_and_no_timeout_s_keeps_legacy_name_rules(ns):
    assert ns["_tier_timeout_s"]({"model": TINY, "context_window": 16384}, TINY) == 120
    assert ns["_tier_timeout_s"]({"model": HEAVY, "context_window": 16384}, HEAVY) == 300
    assert ns["_tier_timeout_s"]({"model": TINY}, TINY) == 120
    assert ns["_tier_timeout_s"]({}, HEAVY) == 300
    assert ns["_tier_timeout_s"](None, HEAVY) == 300          # never raises on a bad spec
    assert ns["_tier_timeout_s"]({"context_window": "big"}, TINY) == 120


def test_legacy_name_rules_unchanged():
    ns = _load_namespace()
    assert ns["_LANE_TIMEOUT_HEAVY_NAME_HINTS"] == ("131k", "35b", "qwen3.6", "laguna",
                                                    "coder-next", "nemotron")
    for m in ("huihui-e2b-131k", HEAVY, "laguna-xs.2-131k", "qwen3-coder-next:q4_K_M",
              "nvidia/nemotron-3-nano-30b-a3b:free"):
        assert ns["_lane_timeout"](m) == 300, m
    for m in (TINY, GEMMA, "nomic-embed-text", "", None):
        assert ns["_lane_timeout"](m) == 120, m


def test_conf_overrides_still_apply_to_both_lanes():
    ns = _load_namespace(conf={"HELM_TIMEOUT_HEAVY_S": "420", "HELM_TIMEOUT_FAST_S": "90"})
    assert ns["_tier_timeout_s"]({"context_window": 131072}, GEMMA) == 420
    assert ns["_tier_timeout_s"]({"context_window": 16384}, TINY) == 90
    assert ns["_tier_timeout_s"]({"timeout_s": 900, "context_window": 131072}, GEMMA) == 900
    bad = _load_namespace(conf={"HELM_TIMEOUT_HEAVY_S": "x"})
    assert bad["_tier_timeout_s"]({"context_window": 131072}, GEMMA) == 300
    assert bad["_bad"][0][0] == "HELM_TIMEOUT_HEAVY_S"


# ------------------------------------------------------------------ the wire call --

def _capture_urlopen(ns, exc=None):
    seen = {}

    def urlopen(req, timeout=None):
        seen["timeout"] = timeout
        seen["body"] = json.loads(req.data)
        raise exc or urllib.error.URLError("stop")
    ns["urllib"] = type("U", (), {})()
    ns["urllib"].request = type("R", (), {"Request": urllib.request.Request, "urlopen": staticmethod(urlopen)})
    ns["urllib"].error = urllib.error
    ns["urllib"].parse = urllib.parse
    return seen


def test_call_ollama_uses_the_tier_timeout_and_strips_the_log_key(ns):
    seen = _capture_urlopen(ns)
    ns["_call_ollama"](GEMMA, {"messages": [], "_ollama_timeout_s": 900}, timeout_s=900)
    assert seen["timeout"] == 900
    assert "_ollama_timeout_s" not in seen["body"]
    assert "_ollama_timeout_s" in ns["_WR_PAYLOAD_KEYS"]


def test_call_ollama_without_timeout_s_falls_back_to_legacy_name_rule(ns):
    seen = _capture_urlopen(ns)
    ns["_call_ollama"](GEMMA, {"messages": []})
    assert seen["timeout"] == 120
    seen = _capture_urlopen(ns)
    ns["_call_ollama"](HEAVY, {"messages": []}, timeout_s=None)
    assert seen["timeout"] == 300
    seen = _capture_urlopen(ns)
    ns["_call_ollama"](HEAVY, {"messages": []}, base_url="http://127.0.0.1:11535", timeout_s=7)
    assert seen["timeout"] == 7


def test_timeout_502_names_the_timeout_it_ran_under(ns):
    _capture_urlopen(ns, exc=urllib.error.URLError(socket.timeout("timed out")))
    status, body = ns["_call_ollama"](GEMMA, {"messages": [], "agent_id": "example-extract"},
                                      timeout_s=900)
    assert status == 502
    assert body["error"].startswith("ollama_unreachable:")
    assert body["error_id"] == "HELM-OLLAMA-CALL-TIMEOUT"
    assert body["timeout_s"] == 900 and body["model"] == GEMMA and "elapsed_s" in body
    ev = [e for e in ns["_events"] if e.get("event") == "ollama_call_timeout"]
    assert len(ev) == 1 and ev[0]["timeout_s"] == 900 and ev[0]["agent_id"] == "example-extract"


def test_cold_load_timeout_still_wins_and_carries_the_tier_timeout(ns):
    _capture_urlopen(ns, exc=urllib.error.URLError(socket.timeout("timed out")))
    status, body = ns["_call_ollama"](GEMMA, {"messages": [], "_memfit_cold": True}, timeout_s=900)
    assert status == 502 and body["cold_load"] is True and body["timeout_s"] == 900
    kinds = [e.get("event") for e in ns["_events"]]
    assert "memfit_load_timeout" in kinds and "ollama_call_timeout" not in kinds


def test_non_timeout_transport_error_is_unchanged(ns):
    _capture_urlopen(ns, exc=urllib.error.URLError("connection refused"))
    status, body = ns["_call_ollama"](GEMMA, {"messages": []}, timeout_s=900)
    assert status == 502 and body == {"error": "ollama_unreachable: <urlopen error connection refused>",
                                      "provider": "ollama"}
    assert not [e for e in ns["_events"] if e.get("event") == "ollama_call_timeout"]


def test_ollama_timeout_fields(ns):
    assert ns["_ollama_timeout_fields"]({"_ollama_timeout_s": 900}) == {"ollama_timeout_s": 900}
    assert ns["_ollama_timeout_fields"]({}) == {}
    assert ns["_ollama_timeout_fields"](None) == {}


# ------------------------------------------------------------------ wiring (static) --

def test_dispatch_resolves_the_tier_timeout_and_passes_it_to_call_ollama():
    src = _SRC.read_text()
    tree = ast.parse(src)
    disp = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    dsrc = ast.get_source_segment(src, disp)
    assert 'payload.pop("_ollama_timeout_s", None)' in dsrc            # never carried across tiers
    assert dsrc.index('globals().get("_tier_timeout_s")') < dsrc.index("_call_ollama(model, payload")
    assert "_call_ollama(model, payload, base_url=_tier_base, timeout_s=_tier_to)" in dsrc
    assert "_call_ollama(model, payload, timeout_s=_tier_to)" in dsrc
    assert 'payload["_ollama_timeout_s"] = _tier_to' in dsrc
    # the route events log it; _lane_timeout(model) no longer decides the wire timeout
    assert src.count("**_ollama_timeout_fields(") >= 3
    assert "urlopen(req, timeout=_to)" in src
    assert "urlopen(req, timeout=_lane_timeout(model))" not in src
    assert _ver((_REPO / "VERSION").read_text()) >= (2, 22)


# ------------------------------------------------------------------ shipped config --

def _ollama_tiers():
    from _shipped_config import shipped_tiers      # HELM-285/289: TEST_* bake-off tiers are not shipped
    d = yaml.safe_load(_ROUTES.read_text())
    return {k: v for k, v in shipped_tiers(d).items() if v.get("provider") == "ollama"}


def test_shipped_local_extract_has_an_explicit_900s_timeout():
    t = _ollama_tiers()["LOCAL_EXTRACT"]
    assert t["timeout_s"] == 900 and t["context_window"] == 131072 and "gemma-4-26B" in t["model"]


def test_shipped_config_changes_no_other_ollama_tier_timeout():
    """Regression guard for "nothing else changes": every Ollama tier except LOCAL_EXTRACT
    resolves to exactly what the legacy model-name rule gave it before HELM-248."""
    ns = _load_namespace()
    changed = {}
    for key, spec in _ollama_tiers().items():
        spec = dict(spec, key=key)
        before, after = ns["_lane_timeout"](spec["model"]), ns["_tier_timeout_s"](spec, spec["model"])
        if before != after:
            changed[key] = (before, after)
    # R2 S-1: tiers that later got an explicit timeout_s (LOCAL_EMAIL_SUMMARY, LOCAL_GRADER) change too;
    # the guard is that ONLY tiers with an explicit timeout_s change, and LOCAL_EXTRACT is exactly 120 -> 900.
    assert changed.get("LOCAL_EXTRACT") == (120, 900), changed
    assert all("timeout_s" in _ollama_tiers()[k] for k in changed), changed
    assert ns["_bad"] == []
