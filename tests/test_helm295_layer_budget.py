"""HELM-295 (R2 O-1): memfit layer budget summed across every instance of the layer, pending
reservations keyed (instance, model), and HELM-288 (b): a resident runner at another num_ctx is
a cold load whose resident bytes are credited back.

Memfit functions are AST-extracted from helm-proxy-v2.py and exec'd in an isolated namespace
(no network, no config reads), the same harness shape as test_helm292_memfit_swap_gate.py,
plus the three new O-1 helpers."""
import ast
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_WANTED_FUNCS = {
    "_memfit_conf", "_memfit_enabled", "_memfit_prio_num", "_memfit_protected_models",
    "_memfit_is_protected", "_memfit_ollama_url", "_memfit_fetch_json", "_memfit_post_json",
    "_memfit_loaded", "_memfit_sizes", "_memfit_note_use", "_memfit_resident_users",
    "_memfit_inflight", "_memfit_decide", "_memfit_unload", "_memfit_defer_body",
    "_memfit_headers", "_memfit_record", "_memfit_admit", "_memfit_status",
    "_memfit_pending_drop", "_memfit_parse_map", "_memfit_layer_for", "_memfit_kv_per_token",
    "_memfit_kv_estimate", "_memfit_kv_lookup", "_isolation_model_key",
    # R2 O-1
    "_memfit_layer_sum_enabled", "_memfit_layer_instances", "_memfit_layer_residents",
}
_WANTED_CONSTS = {"_MEMFIT_ERROR", "_MEMFIT_DEFAULTS", "_MEMFIT_LOCK", "_MEMFIT_STATE",
                  "_MEMFIT_MODEL_USE_MAX"}

GB = 1024 ** 3
MAIN = "http://127.0.0.1:11434"
EMB1 = "http://127.0.0.1:11536"
EMB2 = "http://127.0.0.1:11546"
TINY_POOL = "http://127.0.0.1:11535"
A, B, C = "emb-a:latest", "emb-b:latest", "emb-c:latest"
BOLT = "hf.co/unsloth/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF:UD-Q8_K_XL"
SIZES = {A: 9 * GB, B: 9 * GB, C: 2 * GB, BOLT: 8 * GB}
STAT = {"swap_free_gb": 20.0, "psi_some_avg10": 0.0, "psi_full_avg10": 0.0}


def _load(events):
    tree = ast.parse(_SRC.read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    assert not (_WANTED_FUNCS - got), sorted(_WANTED_FUNCS - got)
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)

    class _Room:
        def snapshot(self):
            return {"inflight": {}}

    ns = {
        "__name__": "helm295_test_ns", "os": os, "time": time, "threading": threading, "json": json,
        "urllib": urllib, "datetime": datetime, "timezone": timezone,
        "_conf": {"OLLAMA_HOST": "127.0.0.1", "OLLAMA_PORT": "11434"},
        "_routes": {"tiers": {}},
        "_priorities": {"_default": 6},
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": lambda key, val, default, exc: default,
        "_is_memory_critical_caller": lambda aid: False,
        "_WAITING_ROOM": _Room(),
        # the reconciler's instance list is reused as is (O-1 REUSE-DECISION)
        "_residency_instances": lambda: [(None, "ollama"), (EMB1, "embed"), (EMB2, "embed"),
                                         (TINY_POOL, "tiny")],
    }
    exec(compile(mod, str(_SRC), "exec"), ns)
    return ns


@pytest.fixture
def ns(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HELM_MEMFIT_LAYER_BUDGET_GB", "tiny=16,embed=20")
    monkeypatch.setenv("HELM_MEMFIT_PS_TTL_S", "0")       # every admit re-reads /api/ps
    monkeypatch.setenv("HELM_MEMFIT_PS_FAIL_TTL_S", "0")
    events = []
    n = _load(events)
    n["_events"] = events
    return n


class _Box:
    """Fake instances {base: [(model, size, ctx)]}; `down` = bases whose /api/ps raises."""

    def __init__(self, resident, mem=100 * GB):
        self.resident, self.mem, self.down, self.urls = resident, mem, set(), []

    def fetch(self, url):
        self.urls.append(url)
        u = urllib.parse.urlsplit(url)
        base = f"{u.scheme}://{u.netloc}"
        if url.endswith("/api/ps"):
            if base in self.down:
                raise OSError("connection refused")
            return {"models": [{"name": m, "size": s, "context_length": c}
                               for m, s, c in self.resident.get(base, [])]}
        if url.endswith("/api/tags"):
            return {"models": [{"name": m, "size": s} for m, s in SIZES.items()]}
        raise AssertionError(url)

    def ps_bases(self):
        return [u.rsplit("/api/ps", 1)[0] for u in self.urls if u.endswith("/api/ps")]


def _admit(ns, box, model, base, backend, send_num_ctx=None):
    return ns["_memfit_admit"](model, "test-agent", 5, base_url=base, backend=backend,
                               fetch=box.fetch, post=lambda u, b: True, sleep=lambda s: None,
                               meminfo=lambda: box.mem, memstat=dict(STAT),
                               show_post=lambda u, b: {}, send_num_ctx=send_num_ctx)


def test_layer_sum_across_instances_defers_over_budget(ns):
    # two embed instances 9 + 9 GiB, budget 20, cold C (2 GiB file -> ~3.5 GiB load) on EMB2
    box = _Box({EMB1: [(A, 9 * GB, 8192)], EMB2: [(B, 9 * GB, 8192)]})
    ok, body, cold = _admit(ns, box, C, EMB2, "embed")
    assert ok is False and body["reason"] == "layer_budget"
    assert body["layer_resident_gb"] == 18.0 and body["layer_budget_gb"] == 20.0
    defer = [e for e in ns["_events"] if e["event"] == "memfit_defer"][-1]
    assert defer["layer_sum"] is True


def test_flag_false_is_v233_per_instance(ns, monkeypatch):
    monkeypatch.setenv("HELM_MEMFIT_LAYER_SUM_INSTANCES", "false")
    box = _Box({EMB1: [(A, 9 * GB, 8192)], EMB2: [(B, 9 * GB, 8192)]})
    ok, body, cold = _admit(ns, box, C, EMB2, "embed")
    assert (ok, body, cold) == (True, None, True)           # 9 + 3.5 <= 20 on EMB2 alone
    assert box.ps_bases() == [EMB2]                          # the other instance is never read
    assert list(ns["_MEMFIT_STATE"]["pending"]) == [(EMB2, ns["_isolation_model_key"](C))]


def test_pending_box_wide_for_ram_per_layer_for_budget(ns):
    now = time.monotonic()
    pend = ns["_MEMFIT_STATE"]["pending"]
    pend[(TINY_POOL, "other-tiny")] = (30 * GB, now)       # other layer: RAM only
    pend[(EMB1, ns["_isolation_model_key"](C))] = (8 * GB, now)   # same model, OTHER instance = second copy
    resident = [{"name": B, "size": 9 * GB}]
    sizes = {ns["_isolation_model_key"](k): v for k, v in SIZES.items()}
    kw = dict(now=now, layer="embed", memstat=dict(STAT), instance=EMB2,
              layer_instances={EMB1, EMB2})
    d = ns["_memfit_decide"](C, "x", 5, resident, sizes, 100 * GB, layer_resident_bytes=9 * GB, **kw)
    assert d["pending_bytes"] == 38 * GB                     # box-wide: both reservations
    assert d["layer_pending_bytes"] == 8 * GB                # budget: only the embed-layer one
    assert d["action"] == "defer" and d["reason"] == "layer_budget"   # 9 + 8 + 3.5 > 20
    assert d["mem_available_bytes"] == 62 * GB
    pend.pop((EMB1, ns["_isolation_model_key"](C)))
    d2 = ns["_memfit_decide"](C, "x", 5, resident, sizes, 100 * GB, layer_resident_bytes=9 * GB, **kw)
    assert d2["action"] == "fits" and d2["layer_pending_bytes"] == 0 and d2["pending_bytes"] == 30 * GB


def test_unreachable_other_instance_marks_partial(ns):
    box = _Box({EMB1: [(A, 9 * GB, 8192)], EMB2: []})
    box.down.add(EMB1)
    assert _admit(ns, box, C, EMB2, "embed")[0] is True      # judged on EMB2 alone, never a fault
    assert _admit(ns, box, C, EMB2, "embed")[0] is True
    st = ns["_memfit_status"]()
    assert st["layer_sum_partial"] is True and st["layer_sum_partial_total"] == 2
    partial = [e for e in ns["_events"] if e["event"] == "memfit_layer_sum_partial"]
    assert len(partial) == 1 and partial[0]["missing"] == [EMB1]   # logged once per episode
    # once EMB1 has answered, its last good residents stand in when it drops again
    box.down.clear()
    assert _admit(ns, box, C, EMB2, "embed")[0] is True
    assert ns["_memfit_status"]()["layer_sum_partial"] is False
    box.down.add(EMB1)
    box.resident[EMB2] = [(B, 9 * GB, 8192)]
    ok, body, _ = _admit(ns, box, C, EMB2, "embed")
    assert ok is False and body["layer_resident_gb"] == 18.0   # 9 (cached EMB1) + 9 (EMB2)
    assert ns["_memfit_status"]()["layer_sum_partial_total"] == 2


def test_ctx_mismatch_is_cold_and_credits_resident_bytes(ns):
    # Bolt resident on the tiny pool at 8192; HELM sends 16384 -> Ollama reloads that runner.
    # Without the credit: 8 resident + ~14 load > 16 budget would defer.
    box = _Box({TINY_POOL: [(BOLT, 8 * GB, 8192)]})
    ok, body, cold = _admit(ns, box, BOLT, TINY_POOL, "tiny", send_num_ctx=16384)
    assert (ok, body, cold) == (True, None, True)
    ev = [e for e in ns["_events"] if e["event"] == "memfit_admit"][-1]
    assert ev["reason_detail"] == "ctx_reload" and ev["credited_bytes"] == 8 * GB
    assert ev["layer_resident_bytes"] == 0 and ev["mem_available_bytes"] == 100 * GB + 8 * GB
    assert ns["_memfit_status"]()["ctx_reloads_total"] == 1
    # same context, or none sent: resident exactly as before
    assert _admit(ns, box, BOLT, TINY_POOL, "tiny", send_num_ctx=8192) == (True, None, False)
    assert _admit(ns, box, BOLT, TINY_POOL, "tiny") == (True, None, False)
    assert ns["_memfit_status"]()["ctx_reloads_total"] == 1


def test_resident_fast_path_fetches_target_only(ns):
    box = _Box({EMB1: [(A, 9 * GB, 8192)], EMB2: [(B, 9 * GB, 8192)]})
    assert _admit(ns, box, B, EMB2, "embed") == (True, None, False)
    assert box.ps_bases() == [EMB2]
    assert not [e for e in ns["_events"] if e["event"] == "memfit_layer_sum_partial"]
