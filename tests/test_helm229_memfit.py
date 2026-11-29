"""HELM-229 tests (v2.15): memory-fit admission for cold local loads.

Same safety pattern as the other suites: the proxy is never imported; the HELM-229
functions (+ _isolation_model_key, _call_ollama) are AST-extracted and exec'd in an
isolated namespace with no network and no config reads. Every I/O seam
(fetch/post/sleep/meminfo, WaitingRoom snapshot, memory-roster test) is injected.

Run:  python3 -m pytest /srv/helm/tests/test_helm229_memfit.py -q
"""
import ast
import json
import os
import socket
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SEARCH = [
    os.environ.get("HELM_THERMAL_SRC") or "",
    str(Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"),
]
_WANTED_FUNCS = {
    "_memfit_conf", "_memfit_enabled", "_memfit_prio_num", "_memfit_protected_models",
    "_memfit_is_protected", "_memfit_mem_available_bytes", "_memfit_ollama_url",
    "_memfit_fetch_json", "_memfit_loaded", "_memfit_sizes", "_memfit_note_use",
    "_memfit_resident_users", "_memfit_inflight", "_memfit_decide", "_memfit_unload",
    "_memfit_defer_body", "_memfit_headers", "_memfit_record", "_memfit_admit",
    "_memfit_status", "_memfit_is_timeout", "_isolation_model_key", "_call_ollama",
    "_memfit_pending_drop",
    # HELM-292 (v2.31): KV estimate, layer budget, swap/PSI gates
    "_memfit_parse_map", "_memfit_layer_for", "_memfit_kv_per_token", "_memfit_kv_estimate",
    "_memfit_kv_lookup", "_memfit_post_json",
}
_WANTED_CONSTS = {"_MEMFIT_ERROR", "_MEMFIT_LOAD_TIMEOUT_ERROR", "_MEMFIT_LOAD_TIMEOUT_ERROR_ID",
                  "_MEMFIT_DEFAULTS", "_MEMFIT_LOCK", "_MEMFIT_STATE", "_MEMFIT_MODEL_USE_MAX",
                  "_WR_PAYLOAD_KEYS"}

GB = 1024 ** 3
CODER = "qwen3-coder-next:q4_K_M"
HEAVY = "huihui_ai/Qwen3.6-abliterated:35b"


def _ver(text: str) -> tuple:
    """HELM-343 3.4.3: VERSION is dotted (3.4.3); float() broke on the third component from 3.4.1 on."""
    return tuple(int(x) for x in text.strip().split("."))

def _src_path():
    p = next((Path(p) for p in _SEARCH if p and Path(p).exists()), None)
    assert p is not None, f"no proxy source in {_SEARCH!r}"
    return p


def _load(events):
    tree = ast.parse(_src_path().read_text())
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
    assert not missing, f"missing in {_src_path()}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)

    class _Room:
        inflight = {}

        def snapshot(self):
            return {"inflight": dict(self.inflight)}

    ns = {
        "__name__": "helm229_test_ns",
        "os": os, "time": time, "threading": threading, "json": json, "socket": socket,
        "urllib": urllib, "datetime": datetime, "timezone": timezone,
        # HELM-292 (v2.31): this suite tests the v2.15 eviction/reservation logic with its
        # original arithmetic (need = size x 1.15 + 6 GiB). The v2.31 defaults (reserve 10,
        # KV estimate, swap/PSI/layer gates) are covered by tests/test_helm292_memfit_swap_gate.py.
        "_conf": {"OLLAMA_HOST": "127.0.0.1", "OLLAMA_PORT": "11434",
                  "HELM_MEMFIT_RESERVE_GB": "6", "HELM_MEMFIT_KV_FALLBACK_PCT": "0"},
        "_routes": {"residency": {"tier1_always_warm": [{"name": "nomic-embed-text"}]}},
        "_priorities": {"_default": 6},
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": lambda key, val, default, exc: default,
        "_is_memory_critical_caller": lambda aid: "example-memory" in str(aid or "").lower(),
        "_WAITING_ROOM": _Room(),
        "_ollama_tool_calls_in": lambda b: b,
        "_lane_timeout": lambda m: 300,
        "_record_ollama_outcome": lambda s: None,
        "_record_call_latency": lambda ms: None,
        "identify": lambda body, fb: {"agent_id": body.get("agent_id") or fb},
    }
    exec(compile(mod, str(_src_path()), "exec"), ns)
    return ns


@pytest.fixture
def ns(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    events = []
    n = _load(events)
    n["_events"] = events
    return n


def _ps(*models):
    return {"models": [{"name": name, "size": size} for name, size in models]}


def _tags():
    return {"models": [{"name": CODER, "size": 52 * GB}, {"name": HEAVY, "size": 24 * GB},
                       {"name": "nomic-embed-text:latest", "size": 300_000_000},
                       {"name": "huihui-e2b-16k:latest", "size": 7 * GB}]}


class _Ollama:
    """Fake Ollama: resident set + accepted unload requests."""

    def __init__(self, resident, mem_available, mem_after_unload=None, drop_on_unload=True):
        self.resident = dict(resident)          # name -> size
        self.mem = mem_available
        self.mem_after = mem_after_unload
        self.drop = drop_on_unload
        self.unloads = []
        self.ps_calls = 0

    def fetch(self, url):
        if url.endswith("/api/ps"):
            self.ps_calls += 1
            return _ps(*self.resident.items())
        if url.endswith("/api/tags"):
            return _tags()
        raise AssertionError(url)

    def post(self, url, body):
        assert url.endswith("/api/generate")
        b = json.loads(body)
        assert b["keep_alive"] == 0
        self.unloads.append(b["model"])
        if self.drop:
            for name in list(self.resident):
                if name == b["model"] or name == b["model"] + ":latest":
                    self.resident.pop(name)
            if self.mem_after is not None:
                self.mem = self.mem_after
        return True

    def meminfo(self):
        return self.mem


def _admit(ns, oll, model=CODER, agent="example-coder-harness", prio=4):
    return ns["_memfit_admit"](model, agent, prio, fetch=oll.fetch, post=oll.post,
                               sleep=lambda s: None, meminfo=oll.meminfo)


# ---------------------------------------------------------------- fits -> admit
def test_fits_admits_cold(ns):
    oll = _Ollama({"nomic-embed-text:latest": 300_000_000}, mem_available=100 * GB)
    ok, body, cold = _admit(ns, oll)
    assert (ok, body, cold) == (True, None, True)
    assert oll.unloads == []
    st = ns["_memfit_status"]()
    assert st["admits_fit_total"] == 1 and st["deferrals_total"] == 0
    assert st["last_decision"]["action"] == "fits"
    ev = [e for e in ns["_events"] if e["event"] == "memfit_admit"]
    assert ev and ev[0]["need_bytes"] == int(52 * GB * 1.15) + 6 * GB


def test_resident_admits_warm_without_size_lookup(ns):
    oll = _Ollama({CODER: 52 * GB}, mem_available=1 * GB)   # no room, but already loaded
    ok, body, cold = _admit(ns, oll)
    assert (ok, body, cold) == (True, None, False)
    assert ns["_memfit_status"]()["admits_resident_total"] == 1


# ------------------------------------- does not fit + idle lower-prio -> evict, admit
def test_idle_lower_priority_resident_is_evicted_then_admitted(ns):
    oll = _Ollama({HEAVY: 24 * GB, "nomic-embed-text:latest": 300_000_000},
                  mem_available=50 * GB, mem_after_unload=74 * GB)
    # HEAVY was last used by a P5 caller 10 minutes ago: idle + lower priority than P4.
    ns["_memfit_note_use"](HEAVY, 5, now=time.monotonic() - 600)
    ok, body, cold = _admit(ns, oll, prio=4)
    assert (ok, body, cold) == (True, None, True)
    assert oll.unloads == [HEAVY]
    st = ns["_memfit_status"]()
    assert st["evictions_total"] == 1 and st["admits_evict_total"] == 1
    kinds = [e["event"] for e in ns["_events"]]
    assert kinds.index("memfit_evict") < kinds.index("memfit_admit")
    assert "nomic-embed-text" not in oll.unloads


def test_equal_priority_idle_resident_is_evictable(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=50 * GB, mem_after_unload=74 * GB)
    ns["_memfit_note_use"](HEAVY, 4, now=time.monotonic() - 600)
    ok, _, _ = _admit(ns, oll, prio=4)
    assert ok and oll.unloads == [HEAVY]


def test_never_routed_resident_counts_as_default_priority_user(ns):
    # HELM never forwarded to HEAVY (loaded around HELM): no known user => _default (6).
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=50 * GB, mem_after_unload=74 * GB)
    ok, _, _ = _admit(ns, oll, prio=4)
    assert ok and oll.unloads == [HEAVY]


# ------------------------------------------ does not fit + nothing evictable -> 503
def test_higher_priority_user_blocks_eviction_defers_503(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=50 * GB)
    ns["_memfit_note_use"](HEAVY, 2, now=time.monotonic() - 300)   # P2 user 5 min ago: idle, in window
    ok, body, cold = _admit(ns, oll, prio=4)
    assert ok is False and cold is False
    assert body["error"] == "HELM_MEMFIT_DEFER" and body["status"] == "deferred"
    assert body["retry_after_ms"] == 60_000
    assert ns["_memfit_headers"](body) == {"Retry-After": "60", "X-HELM-Memfit": "deferred"}
    assert body["blocking"][0]["model"] == HEAVY
    assert body["blocking"][0]["reason"] == "higher_priority_user(P2)"
    assert body["shortfall_gb"] == round((int(52 * GB * 1.15) + 6 * GB - 50 * GB) / GB, 1)
    assert oll.unloads == []
    assert ns["_memfit_status"]()["deferrals_total"] == 1
    assert any(e["event"] == "memfit_defer" for e in ns["_events"])


def test_recently_used_resident_blocks_eviction(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=50 * GB)
    ns["_memfit_note_use"](HEAVY, 6)   # just now
    ok, body, _ = _admit(ns, oll, prio=4)
    assert ok is False and body["blocking"][0]["reason"] == "recently_used"


def test_inflight_resident_blocks_eviction(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=50 * GB)
    ns["_WAITING_ROOM"].inflight = {HEAVY + "@tiny": 1}
    ok, body, _ = _admit(ns, oll, prio=4)
    assert ok is False and body["blocking"][0]["reason"] == "inflight"


def test_eviction_that_would_still_not_fit_defers_without_evicting(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=10 * GB)   # 10 + 24 < need
    ok, body, _ = _admit(ns, oll, prio=4)
    assert ok is False and body["reason"] == "no_fit"
    assert oll.unloads == [], "nothing is unloaded for a load that still would not fit"


def test_evict_accepted_but_model_stays_defers_evict_timeout(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=50 * GB, drop_on_unload=False)
    ns["_conf"]["HELM_MEMFIT_EVICT_WAIT_S"] = "0"
    ok, body, _ = _admit(ns, oll, prio=4)
    assert ok is False and body["reason"] == "evict_timeout"
    assert oll.unloads == [HEAVY]
    assert ns["_memfit_status"]()["deferrals_total"] == 1


def test_admitted_cold_load_reserves_memory_until_resident(ns):
    ns["_conf"]["HELM_MEMFIT_PS_TTL_S"] = "0"               # no /api/ps cache inside this test
    oll = _Ollama({}, mem_available=90 * GB)
    assert _admit(ns, oll, model=CODER)[0] is True          # 65.8 GB reserved (pending)
    ok, body, _ = _admit(ns, oll, model=HEAVY)              # 90 - 65.8 < 33.6 => defer
    assert ok is False and body["reason"] == "no_fit"
    assert ns["_memfit_status"]()["last_decision"]["action"] == "defer"
    oll.resident[CODER] = 52 * GB                           # Ollama now shows it resident
    ok, _, cold = _admit(ns, oll, model=HEAVY)              # reservation cleared => fits
    assert (ok, cold) == (True, True)


def test_pending_drop_releases_reservation_for_a_load_that_never_starts(ns):
    """HELM-266 review FIX-NOW 3: a later gate (contig) refused the cold load memfit
    admitted; dropping the pending reservation lets the next cold load fit at once."""
    ns["_conf"]["HELM_MEMFIT_PS_TTL_S"] = "0"
    oll = _Ollama({}, mem_available=90 * GB)
    assert _admit(ns, oll, model=CODER)[0] is True          # 65.8 GB reserved (pending)
    assert ns["_memfit_pending_drop"](CODER) is True        # contig deferred it: nothing loads
    assert ns["_memfit_pending_drop"](CODER) is False       # idempotent
    ok, _, cold = _admit(ns, oll, model=HEAVY)              # no phantom => fits
    assert (ok, cold) == (True, True)


# ------------------------------------------------- memory-roster models never evicted
def test_protected_models_never_evicted(ns):
    ns["_conf"]["HELM_MEMFIT_PROTECTED_MODELS"] = "huihui-e2b-16k"
    oll = _Ollama({"nomic-embed-text:latest": 300_000_000, "mxbai-embed-large:latest": 700_000_000,
                   "qwen3-embedding:0.6b-q8_0": 6 * GB, "huihui-e2b-16k:latest": 7 * GB},
                  mem_available=50 * GB)
    ok, body, _ = _admit(ns, oll, prio=1)   # even P1 cannot evict the memory roster
    assert ok is False
    assert oll.unloads == []
    assert {b["reason"] for b in body["blocking"]} == {"protected"}
    assert len(body["blocking"]) == 4
    prot = ns["_memfit_protected_models"]()
    assert {"nomic-embed-text", "huihui-e2b-16k"} <= prot


def test_memory_critical_caller_bypasses_gate_entirely(ns):
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=1 * GB)
    ok, body, cold = _admit(ns, oll, agent="example-memory", prio=1)
    assert (ok, body, cold) == (True, None, False)
    assert oll.ps_calls == 0 and oll.unloads == []


def test_disabled_bypasses_gate(ns):
    ns["_conf"]["HELM_MEMFIT_ENABLED"] = "false"
    oll = _Ollama({HEAVY: 24 * GB}, mem_available=1 * GB)
    assert _admit(ns, oll) == (True, None, False)
    assert oll.ps_calls == 0


# ----------------------------------------------------------------- faults are loud
def test_ps_unreachable_admits_but_counts_and_logs(ns):
    def fetch(url):
        raise OSError("connection refused")
    ok, body, cold = ns["_memfit_admit"](CODER, "example-coder-harness", 4, fetch=fetch,
                                         post=None, sleep=lambda s: None, meminfo=lambda: 50 * GB)
    assert (ok, body, cold) == (True, None, False)
    st = ns["_memfit_status"]()
    assert st["faults_total"] == 1 and "ps_unreachable" in st["last_fault"]["error"]
    ev = [e for e in ns["_events"] if e["event"] == "memfit_fault"]
    assert ev and ev[0]["error_id"] == "HELM-MEMFIT-FAULT"


def test_bad_conf_value_applies_default(ns):
    ns["_conf"]["HELM_MEMFIT_RESERVE_GB"] = "lots"
    assert ns["_memfit_conf"]("HELM_MEMFIT_RESERVE_GB", float) == 10.0   # HELM-292: default 6 -> 10


# ----------------------------------------------------- cold load timeout is NAMED
def _fake_urllib(exc):
    def urlopen(req, timeout=None):
        raise exc
    return types.SimpleNamespace(
        request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=urlopen),
        error=urllib.error, parse=urllib.parse)


def test_cold_load_timeout_is_named_not_unreachable(ns):
    ns["urllib"] = _fake_urllib(socket.timeout("timed out"))
    status, body = ns["_call_ollama"](CODER, {"messages": [], "_memfit_cold": True,
                                              "agent_id": "example-coder-harness"})
    assert status == 502
    assert body["error"].startswith("ollama_load_timeout:")
    assert body["error_id"] == "HELM-OLLAMA-LOAD-TIMEOUT" and body["cold_load"] is True
    assert ns["_memfit_status"]()["load_timeouts_total"] == 1
    assert any(e["event"] == "memfit_load_timeout" for e in ns["_events"])


def test_warm_timeout_stays_ollama_unreachable(ns):
    ns["urllib"] = _fake_urllib(socket.timeout("timed out"))
    status, body = ns["_call_ollama"](CODER, {"messages": []})
    assert status == 502 and body["error"].startswith("ollama_unreachable:")
    assert ns["_memfit_status"]()["load_timeouts_total"] == 0


def test_memfit_cold_never_reaches_the_wire(ns):
    seen = {}

    def urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data)
        raise urllib.error.URLError("stop")
    ns["urllib"] = types.SimpleNamespace(
        request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=urlopen),
        error=urllib.error, parse=urllib.parse)
    ns["_call_ollama"](CODER, {"messages": [], "_memfit_cold": True})
    assert "_memfit_cold" not in seen["body"]


# ------------------------------------------------------------ wiring (static checks)
def test_dispatch_wires_memfit_before_call_ollama_and_pressure_publishes_it():
    src = _src_path().read_text()
    tree = ast.parse(src)
    disp = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    dsrc = ast.get_source_segment(src, disp)
    assert dsrc.index('globals().get("_memfit_admit")') < dsrc.index("_call_ollama(model, payload")
    assert 'payload.pop("_memfit_cold", None)' in dsrc
    assert "_memfit_note_use(model, eff_priority)" in dsrc
    pst = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_pressure_state")
    assert '"memfit"' in ast.get_source_segment(src, pst)
    # HELM-229 shipped in 2.15; a frozen "== <current>" pin broke on every later bump (2.16, 2.17 —
    # HELM-217 test sweep), so pin the floor, not the moving number.
    assert _ver((Path(__file__).resolve().parent.parent / "VERSION").read_text()) >= (2, 15)
