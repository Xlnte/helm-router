"""HELM-266 (v2.26): contiguous-memory gate for cold loads on every Ollama instance.

Functions are AST-extracted from helm-proxy-v2.py and exec'd with fakes (fetch / read /
run / sleep / clock); nothing here reaches HELM (:18790), Ollama (:11434/:11535), the
kernel (/proc/sys/vm/compact_memory) or alertlib. A test that does is a defect.

Run: /usr/bin/python3 -m pytest /srv/helm/tests/test_helm266_contig_gate.py -q
"""
from __future__ import annotations

import ast
import json
import os
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SEARCH = os.environ.get("HELM_THERMAL_SRC") or str(Path(__file__).resolve().parent.parent / "helm-proxy-v2.py")
_WANTED_PREFIX = "_contig_"
_WANTED_FUNCS = {"_memfit_ollama_url", "_memfit_prio_num", "_isolation_model_key", "_memfit_fetch_json", "_alertlib_ensure_path"}
_WANTED_CONST_PREFIX = "_CONTIG_"

MB = 1024 ** 2
E2B = "huihui-e2b-16k"
HEAVY = "huihui_ai/Qwen3.6-abliterated:35b"
TINY = "http://127.0.0.1:11535"


def _src_path():
    return Path(_SEARCH)


def _load(events):
    tree = ast.parse(_src_path().read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and (node.name.startswith(_WANTED_PREFIX) or node.name in _WANTED_FUNCS):
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if any(n.startswith(_WANTED_CONST_PREFIX) for n in names):
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    assert "_contig_gate_admit" in got and "_contig_load_done" in got, sorted(got)
    assert not (_WANTED_FUNCS - got), sorted(_WANTED_FUNCS - got)
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    presi = []
    ns = {
        "__name__": "helm266_test_ns",
        "os": os, "time": time, "threading": threading, "json": json, "socket": socket,
        "subprocess": subprocess, "sys": sys, "urllib": urllib,
        "datetime": datetime, "timezone": timezone,
        "_conf": {"OLLAMA_HOST": "127.0.0.1", "OLLAMA_PORT": "11434",
                  "HELM_CONTIG_ALERT_ENABLED": "false",
                  # HELM-282 (v2.28): the baseline suite pins v2.27 behaviour; the flush
                  # path is covered by tests/test_helm282_cache_flush.py, which turns it on.
                  "HELM_CONTIG_FLUSH_ENABLED": "false"},
        "_priorities": {"_default": 6},
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": lambda key, val, default, exc: events.append(
            {"event": "helm_conf_bad_value", "key": key}) or default,
        "_is_memory_critical_caller": lambda aid: "example-memory" in str(aid or "").lower(),
        "_tg_send_presi": lambda text: presi.append(text) or True,
        "_presi": presi,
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


def _bi(o9=0, o10=0, o11=0, extra_node=None):
    """buddyinfo text: live 20261021 16:40 shape, Normal high orders parameterised."""
    dma = "Node 0, zone      DMA    650    406    243    120     81      7     11      8      7     13      9      4      2     11\n"
    # orders 0..13; order 8 fixed at 1 (live), orders 9/10/11 parameterised, 12/13 zero
    normal = f"Node 0, zone   Normal  31798 114905  83965  78513   2967   2635   1772    769      1 {o9:6d} {o10:6d} {o11:6d}      0      0\n"
    return dma + normal + (extra_node or "")


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class _Ollamas:
    """Fake fleet: instance -> {model_name: size}; /api/ps per instance; counts fetches."""

    def __init__(self, **by_instance):
        self.res = {k: dict(v) for k, v in by_instance.items()}
        self.calls = []
        self.on_fetch = None   # hook(instance) -> may mutate residency (load "lands")

    def _inst(self, url):
        return urllib.parse.urlsplit(url).netloc

    def fetch(self, url):
        inst = self._inst(url)
        self.calls.append(inst)
        if self.on_fetch:
            self.on_fetch(inst, len(self.calls))
        if inst not in self.res:
            raise urllib.error.URLError("refused")
        return {"models": [{"name": n, "size": s} for n, s in self.res[inst].items()]}


class _Kernel:
    """Fake /proc/buddyinfo + compaction command."""

    def __init__(self, text, after_compact=None, rc=0, raise_exc=None):
        self.text = text
        self.after = after_compact
        self.rc = rc
        self.raise_exc = raise_exc
        self.runs = []

    def read(self):
        return self.text

    def run(self, cmd, timeout):
        self.runs.append((list(cmd), timeout))
        if self.raise_exc:
            raise self.raise_exc
        if self.after is not None:
            self.text = self.after
        return self.rc, "" if self.rc == 0 else "sudo: a password is required"


def _gate(ns, model, agent="example-grader-extract", prio=5, base_url=TINY, fleet=None, kern=None,
          clock=None, known_cold=None):
    clock = clock or _Clock()
    return ns["_contig_gate_admit"](model, agent, prio, base_url=base_url, known_cold=known_cold,
                                    fetch=fleet.fetch if fleet else None,
                                    read=kern.read if kern else None,
                                    run=kern.run if kern else None,
                                    sleep=clock.sleep, clock=clock)


def _ev(ns, name):
    return [e for e in ns["_events"] if e.get("event") == name]


# ---------------------------------------------------------------- parsing / config

def test_parse_live_shape_zero_supply(ns):
    sup = ns["_contig_parse_buddyinfo"](_bi(), 9, page_size=4096)
    assert sup["zone"] == "Normal" and sup["min_order"] == 9
    assert sup["blocks"][:4] == [31798, 114905, 83965, 78513]
    assert sup["blocks_ge_min"] == 0 and sup["blocks_ge10"] == 0 and sup["supply_mb"] == 0.0


def test_parse_supply_counts_orders_at_and_above_min(ns):
    sup = ns["_contig_parse_buddyinfo"](_bi(o9=16, o10=4, o11=1), 9, page_size=4096)
    # 16 x 2 MB + 4 x 4 MB + 1 x 8 MB = 56 MB; DMA zone ignored
    assert sup["supply_mb"] == 56.0 and sup["blocks_ge_min"] == 21 and sup["blocks_ge10"] == 5
    sup10 = ns["_contig_parse_buddyinfo"](_bi(o9=16, o10=4, o11=1), 10, page_size=4096)
    assert sup10["supply_mb"] == 24.0 and sup10["blocks_ge_min"] == 5


def test_parse_sums_nodes_and_rejects_malformed(ns):
    two = _bi(o9=2, extra_node="Node 1, zone   Normal      0      0      0      0      0      0      0      0      0      3      0      0      0      0\n")
    assert ns["_contig_parse_buddyinfo"](two, 9, page_size=4096)["blocks_ge_min"] == 5
    assert ns["_contig_parse_buddyinfo"]("", 9) is None
    assert ns["_contig_parse_buddyinfo"]("Node 0, zone      DMA    1 2 3\n", 9) is None
    assert ns["_contig_parse_buddyinfo"]("Node 0, zone   Normal  1 x 3\n", 9) is None


def test_conf_defaults_env_and_bad_value(ns, monkeypatch):
    assert ns["_contig_conf"]("HELM_CONTIG_NEED_MB", float) == 64.0
    assert ns["_contig_conf"]("HELM_CONTIG_MIN_ORDER", int) == 9
    assert ns["_contig_enabled"]() is True
    ns["_conf"]["HELM_CONTIG_NEED_MB"] = "96"
    assert ns["_contig_conf"]("HELM_CONTIG_NEED_MB", float) == 96.0
    monkeypatch.setenv("HELM_CONTIG_NEED_MB", "128")
    assert ns["_contig_conf"]("HELM_CONTIG_NEED_MB", float) == 128.0     # env wins
    monkeypatch.setenv("HELM_CONTIG_NEED_MB", "lots")
    assert ns["_contig_conf"]("HELM_CONTIG_NEED_MB", float) == 64.0      # default, loudly
    assert _ev(ns, "helm_conf_bad_value")[0]["key"] == "HELM_CONTIG_NEED_MB"
    ns["_conf"]["HELM_CONTIG_ENABLED"] = "off"
    assert ns["_contig_enabled"]() is False


def test_instance_labels(ns):
    assert ns["_contig_instance"](None) == "main"
    assert ns["_contig_instance"](TINY) == "127.0.0.1:11535"


# ---------------------------------------------------------------- bypasses / warm path

def test_disabled_admits_without_io(ns):
    ns["_conf"]["HELM_CONTIG_ENABLED"] = "false"
    fleet, kern = _Ollamas(), _Kernel(_bi())
    assert _gate(ns, E2B, fleet=fleet, kern=kern) == (True, None, False)
    assert fleet.calls == [] and kern.runs == [] and ns["_events"] == []


def test_memory_critical_caller_bypasses(ns):
    fleet, kern = _Ollamas(), _Kernel(_bi())
    assert _gate(ns, "nomic-embed-text", agent="example-memory", prio=2, base_url=None,
                 fleet=fleet, kern=kern) == (True, None, False)
    assert fleet.calls == [] and ns["_events"] == []


def test_warm_model_admits_with_one_cached_ps_and_no_lock(ns):
    fleet = _Ollamas(**{"127.0.0.1:11535": {E2B + ":latest": 7 * 1024 ** 3}})
    kern = _Kernel(_bi())   # zero supply — irrelevant when warm
    clk = _Clock()
    for _ in range(3):
        assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk) == (True, None, False)
    assert fleet.calls == ["127.0.0.1:11535"]            # TTL cache: one /api/ps for the burst
    assert ns["_CONTIG_STATE"]["admits_warm_total"] == 3
    assert ns["_events"] == [] and kern.runs == []
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()


def test_ps_cache_is_per_instance(ns):
    fleet = _Ollamas(**{"127.0.0.1:11434": {E2B: 7 * 1024 ** 3}, "127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=64))
    assert _gate(ns, E2B, base_url=None, fleet=fleet, kern=kern) == (True, None, False)   # warm on main
    ok, body, cold = _gate(ns, E2B, base_url=TINY, fleet=fleet, kern=kern)               # cold on tiny
    assert (ok, cold) == (True, True) and body is None
    assert _ev(ns, "contig_gate")[0]["instance"] == "127.0.0.1:11535"


# ---------------------------------------------------------------- cold path

def test_cold_with_supply_admits_and_reserves_inflight(ns):
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=40))       # 80 MB >= 64
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert (ok, body, cold) == (True, None, True)
    st = ns["_CONTIG_STATE"]
    assert st["admits_cold_total"] == 1 and st["compactions_total"] == 0 and kern.runs == []
    assert st["inflight"]["instance"] == "127.0.0.1:11535" and st["inflight"]["model_key"] == E2B
    assert st["inflight"]["supply_mb"] == 80.0
    ev = _ev(ns, "contig_gate")[0]
    assert ev["action"] == "admit" and ev["supply_mb"] == 80.0 and ev["need_mb"] == 64.0
    assert ev["blocks_ge_min"] == 40 and ev["compacted"] is False and ev["agent_id"] == "example-grader-extract"
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()


def test_known_cold_skips_the_warm_read(ns):
    fleet = _Ollamas(**{"127.0.0.1:11434": {}})
    kern = _Kernel(_bi(o9=40))
    ok, _, cold = _gate(ns, HEAVY, base_url=None, fleet=fleet, kern=kern, known_cold=True)
    assert ok and cold
    assert fleet.calls == ["127.0.0.1:11434"]     # only the fresh re-check under the lock


def test_short_then_compaction_restores_supply(ns):
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=3), after_compact=_bi(o9=50, o10=2))   # 6 MB -> 108 MB
    clk = _Clock()
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert (ok, body, cold) == (True, None, True)
    assert kern.runs == [(["sudo", "-n", "/usr/local/sbin/helm-compact-memory"], 60.0)]
    st = ns["_CONTIG_STATE"]
    assert st["compactions_total"] == 1 and st["admits_after_compact_total"] == 1
    assert clk.sleeps == []                                     # no wait needed after compaction
    c = _ev(ns, "contig_compact")[0]
    assert c["ok"] and c["supply_before_mb"] == 6.0 and c["supply_after_mb"] == 108.0
    assert _ev(ns, "contig_gate")[0]["action"] == "admit_after_compact"


def test_short_after_compaction_waits_then_defers_503(ns):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"   # v2.26 refusal path (v2.27 admits short by default)
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=1))     # compaction changes nothing
    clk = _Clock()
    ok, body, cold = _gate(ns, E2B, agent="example-grader-score-v2", prio=5, fleet=fleet, kern=kern, clock=clk)
    assert (ok, cold) == (False, False)
    assert body["error"] == "HELM_CONTIG_DEFER" and body["error_id"] == "HELM-MEM-CONTIG-SHORT"
    assert body["status"] == "deferred" and body["reason"] == "contig_short"
    assert body["supply_mb"] == 2.0 and body["need_mb"] == 64.0 and body["compacted"] is True
    assert body["instance"] == "127.0.0.1:11535" and body["agent_id"] == "example-grader-score-v2" and body["priority"] == 5
    assert body["retry_after_ms"] == 30000
    assert ns["_contig_headers"](body) == {"Retry-After": "30", "X-HELM-Contig": "deferred"}
    # bounded: polled every 2 s for 45 s, then gave up
    assert sum(clk.sleeps) >= 45.0 and len(clk.sleeps) == 23
    st = ns["_CONTIG_STATE"]
    assert st["shorts_total"] == 1 and st["admits_cold_total"] == 0 and st["inflight"] is None
    ev = _ev(ns, "contig_short")[0]
    assert ev["error_id"] == "HELM-MEM-CONTIG-SHORT" and ev["waited_ms"] >= 45000
    assert st["last_decision"]["action"] == "defer"
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()


def test_supply_appearing_during_wait_admits(ns):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"   # v2.26 refusal path (v2.27 admits short by default)
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=1))
    ns["_conf"]["HELM_CONTIG_COMPACT_ENABLED"] = "false"
    clk = _Clock()
    orig_sleep = clk.sleep

    def sleep(s):          # supply shows up after the third poll
        orig_sleep(s)
        if len(clk.sleeps) == 3:
            kern.text = _bi(o9=64)
    clk.sleep = sleep
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert (ok, body, cold) == (True, None, True) and kern.runs == []
    assert len(clk.sleeps) == 3 and _ev(ns, "contig_gate")[0]["action"] == "admit"


def test_compaction_is_rate_limited(ns):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"   # v2.26 refusal path (v2.27 admits short by default)
    fleet = _Ollamas(**{"127.0.0.1:11535": {}, "127.0.0.1:11434": {}})
    kern = _Kernel(_bi(o9=1))
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "0"
    clk = _Clock()
    _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)                    # compacts, defers
    _gate(ns, HEAVY, base_url=None, fleet=fleet, kern=kern, clock=clk)   # within 30 s: no second compaction
    assert len(kern.runs) == 1 and ns["_CONTIG_STATE"]["shorts_total"] == 2
    clk.t += 31
    _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert len(kern.runs) == 2


def test_compaction_disabled_never_runs_helper(ns):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"   # v2.26 refusal path (v2.27 admits short by default)
    ns["_conf"]["HELM_CONTIG_COMPACT_ENABLED"] = "false"
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "0"
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=1), after_compact=_bi(o9=99))
    ok, body, _ = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert ok is False and body["compacted"] is False and kern.runs == []


@pytest.mark.parametrize("kern_kw", [
    {"rc": 1},                                                     # sudoers entry missing: "password required"
    {"raise_exc": FileNotFoundError("sudo")},                      # helper not installed
    {"raise_exc": subprocess.TimeoutExpired("x", 60)},             # compaction hung
])
def test_compaction_failure_is_counted_and_gate_still_decides(ns, kern_kw):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"   # v2.26 refusal path (v2.27 admits short by default)
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=1), **kern_kw)
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "0"
    ok, body, _ = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert ok is False and body["reason"] == "contig_short"
    st = ns["_CONTIG_STATE"]
    assert st["compact_errors_total"] == 1 and st["compactions_total"] == 0
    err = _ev(ns, "contig_compact_error")[0]
    assert err["ok"] is False and err["error"]
    assert st["last_compact"]["ok"] is False
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()


# ---------------------------------------------------------------- serialisation across instances

def test_second_cold_load_waits_for_first_to_land(ns):
    fleet = _Ollamas(**{"127.0.0.1:11434": {}, "127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=64))
    clk = _Clock()
    assert _gate(ns, HEAVY, agent="example-jobs-exec-grade", base_url=None, fleet=fleet, kern=kern, clock=clk)[0]
    inflight = ns["_CONTIG_STATE"]["inflight"]
    assert inflight["instance"] == "main" and inflight["base_url"] is None

    def land(inst, n):     # fetch 1-2 = first gate; 3 = tiny warm check; 4 = first inflight poll (not yet); 5 = landed
        if inst == "127.0.0.1:11434" and n >= 5:
            fleet.res["127.0.0.1:11434"][HEAVY] = 26 * 1024 ** 3
    fleet.on_fetch = land
    ok, body, cold = _gate(ns, E2B, base_url=TINY, fleet=fleet, kern=kern, clock=clk)
    assert (ok, body, cold) == (True, None, True)
    st = ns["_CONTIG_STATE"]
    assert st["serialized_waits_total"] == 1 and len(clk.sleeps) >= 1
    ev = _ev(ns, "contig_gate")[-1]
    assert ev["instance"] == "127.0.0.1:11535" and ev["serialized_wait_ms"] >= 2000
    assert st["inflight"]["model_key"] == E2B           # the new cold load is now the in-flight one


def test_load_done_frees_the_loader_early_and_logs_outcome(ns):
    fleet = _Ollamas(**{"127.0.0.1:11434": {}, "127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=64))
    clk = _Clock()
    assert _gate(ns, HEAVY, base_url=None, fleet=fleet, kern=kern, clock=clk)[0]
    clk.t += 7.5
    ns["_contig_load_done"](None, HEAVY, 500, clock=clk)      # Ollama 500 'Load failed'
    assert ns["_CONTIG_STATE"]["inflight"] is None
    done = _ev(ns, "contig_load_done")[0]
    assert done == {**done, "instance": "main", "status": 500, "tracked": True,
                    "supply_at_admit_mb": 128.0, "load_ms": 7500}
    # v2.27: the loader IS free (no inflight wait), but a 500 on an admitted cold load opened
    # the box-wide backoff, so the next cold load is refused for that reason — not loader_busy.
    ok, body, _ = _gate(ns, E2B, base_url=TINY, fleet=fleet, kern=kern, clock=clk)
    assert ok is False and body["reason"] == "load_failed_backoff" and clk.sleeps == []
    clk.t += 31
    ok, _, _ = _gate(ns, E2B, base_url=TINY, fleet=fleet, kern=kern, clock=clk)
    assert ok and ns["_CONTIG_STATE"]["serialized_waits_total"] == 0 and clk.sleeps == []


def test_load_done_for_untracked_pair_is_harmless(ns):
    ns["_contig_load_done"](TINY, E2B, 200)
    assert _ev(ns, "contig_load_done")[0]["tracked"] is False
    assert ns["_CONTIG_STATE"]["inflight"] is None


def test_inflight_ttl_expiry_unblocks(ns):
    fleet = _Ollamas(**{"127.0.0.1:11434": {}, "127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=64))
    clk = _Clock()
    assert _gate(ns, HEAVY, base_url=None, fleet=fleet, kern=kern, clock=clk)[0]
    clk.t += 121                                              # LOAD_TTL_S = 120 passed, never landed
    ok, _, cold = _gate(ns, E2B, base_url=TINY, fleet=fleet, kern=kern, clock=clk)
    assert ok and cold
    assert ns["_CONTIG_STATE"]["inflight_expired_total"] == 1
    assert _ev(ns, "contig_inflight_expired")[0]["model"] == HEAVY


def test_same_model_landed_while_waiting_admits_as_resident(ns):
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=64))
    clk = _Clock()
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0]       # first e2b cold load admitted

    def land(inst, n):
        if n >= 3:
            fleet.res["127.0.0.1:11535"][E2B + ":latest"] = 7 * 1024 ** 3
    fleet.on_fetch = land
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk, known_cold=True)
    assert (ok, body, cold) == (True, None, False)                    # warm now: no second load
    assert ns["_CONTIG_STATE"]["admits_resident_after_wait_total"] == 1
    assert ns["_CONTIG_STATE"]["admits_cold_total"] == 1
    assert len(_ev(ns, "contig_gate")) == 1


def test_queue_full_defers_immediately_without_lock(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=64))
    ns["_CONTIG_STATE"]["waiting"] = 16
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert (ok, cold) == (False, False) and body["reason"] == "queue_full"
    assert body["error_id"] == "HELM-MEM-CONTIG-SHORT"
    st = ns["_CONTIG_STATE"]
    assert st["queue_full_total"] == 1 and st["shorts_total"] == 1 and st["waiting"] == 16
    assert kern.runs == [] and _ev(ns, "contig_short")[0]["reason"] == "queue_full"


def test_loader_busy_beyond_lock_wait_defers(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=64))
    ns["_conf"]["HELM_CONTIG_LOCK_WAIT_S"] = "0.2"
    assert ns["_CONTIG_LOADER"].acquire(blocking=False)      # another cold load holds the slot
    try:
        t0 = time.monotonic()
        ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern)
        assert time.monotonic() - t0 >= 0.19
    finally:
        ns["_CONTIG_LOADER"].release()
    assert (ok, cold) == (False, False) and body["reason"] == "loader_busy"
    st = ns["_CONTIG_STATE"]
    assert st["lock_timeouts_total"] == 1 and st["waiting"] == 0


def test_concurrent_cold_loads_are_serialised_for_real(ns):
    """Two threads, two instances, real lock: the second cannot be admitted until the
    first lands; both end admitted; the loader is free afterwards."""
    fleet = _Ollamas(**{"127.0.0.1:11434": {}, "127.0.0.1:11535": {}})
    kern = _Kernel(_bi(o9=64))
    ns["_conf"]["HELM_CONTIG_POLL_S"] = "0.05"
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "0"      # real clock in this test: never sleep 45 s
    order = []
    results = {}

    def first():
        results["a"] = ns["_contig_gate_admit"](HEAVY, "a", 5, base_url=None, fetch=fleet.fetch,
                                                read=kern.read, run=kern.run)
        order.append("a_admitted")

    def second():
        results["b"] = ns["_contig_gate_admit"](E2B, "b", 5, base_url=TINY, fetch=fleet.fetch,
                                                read=kern.read, run=kern.run)
        order.append("b_admitted")
    ta = threading.Thread(target=first); ta.start(); ta.join(5)
    tb = threading.Thread(target=second); tb.start()
    time.sleep(0.2)
    assert "b_admitted" not in order            # waiting for the 35b to land
    fleet.res["127.0.0.1:11434"][HEAVY] = 1     # it lands
    tb.join(5)
    assert order == ["a_admitted", "b_admitted"]
    assert results["a"][0] and results["b"][0] and results["b"][2]
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()


# ---------------------------------------------------------------- faults (five-point rule)

def test_buddyinfo_unreadable_is_a_logged_fault_that_admits(ns):
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    kern = _Kernel(None)
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert (ok, body, cold) == (True, None, False)
    st = ns["_CONTIG_STATE"]
    assert st["faults_total"] == 1 and "buddyinfo_unreadable" in st["last_fault"]["error"]
    f = _ev(ns, "contig_fault")[0]
    assert f["error_id"] == "HELM-CONTIG-FAULT" and f["effect"] == "admitted_without_contig_check"
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()


def test_ps_unreachable_is_a_logged_fault_that_admits(ns):
    fleet = _Ollamas()           # no instances answer
    kern = _Kernel(_bi(o9=64))
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert (ok, body, cold) == (True, None, False)
    assert "ps_unreachable:127.0.0.1:11535" in ns["_CONTIG_STATE"]["last_fault"]["error"]
    assert _ev(ns, "contig_fault")[0]["instance"] == "127.0.0.1:11535"


def test_gate_never_raises_on_bad_inputs(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=64))
    ok, body, _ = _gate(ns, None, agent=None, prio="P?", fleet=fleet, kern=kern)
    assert ok is True and body is None


# ---------------------------------------------------------------- alerting / status

def test_alert_cooldown_disabled_and_fallback(ns, monkeypatch):
    sent = []
    fake = types.SimpleNamespace(fire=lambda key, text, cd, src, severity=None: sent.append((key, cd, severity)) or True)
    monkeypatch.setitem(sys.modules, "alertlib", fake)
    ns["_conf"]["HELM_CONTIG_ALERT_ENABLED"] = "true"
    clk = _Clock()
    assert ns["_contig_alert"]("short", clk) == "alertlib"
    assert sent == [("helm-contig-short", 300, "HIGH")]
    assert ns["_contig_alert"]("short again", clk) == "cooldown"      # one page per episode
    clk.t += 1801
    fake.fire = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no creds"))
    assert ns["_contig_alert"]("short later", clk) == "presi"          # alertlib failed -> PRESI
    assert ns["_presi"] == ["short later"]
    assert ns["_CONTIG_STATE"]["alerts_total"] == 2
    assert _ev(ns, "contig_alert_error")[0]["via"] == "alertlib"
    ns["_conf"]["HELM_CONTIG_ALERT_ENABLED"] = "false"
    assert ns["_contig_alert"]("x", clk) == "disabled"


def test_defer_pages_once(ns, monkeypatch):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"   # v2.26 refusal path (v2.27 admits short by default)
    sent = []
    monkeypatch.setitem(sys.modules, "alertlib", types.SimpleNamespace(
        fire=lambda key, text, cd, src, severity=None: sent.append(text) or True))
    ns["_conf"]["HELM_CONTIG_ALERT_ENABLED"] = "true"
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "0"
    ns["_conf"]["HELM_CONTIG_COMPACT_ENABLED"] = "false"
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=1))
    clk = _Clock()
    for _ in range(3):
        assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is False
    assert len(sent) == 1 and "HELM-MEM-CONTIG-SHORT" in sent[0] and "127.0.0.1:11535" in sent[0]
    assert ns["_CONTIG_STATE"]["shorts_total"] == 3


def test_status_block(ns):
    st = ns["_contig_status"]()
    for k in ("enabled", "need_mb", "min_order", "compact_enabled", "waiting", "inflight",
              "admits_warm_total", "admits_cold_total", "shorts_total", "compactions_total",
              "compact_errors_total", "queue_full_total", "lock_timeouts_total", "faults_total",
              "alerts_total", "last_decision", "last_supply", "last_compact", "last_fault",
              "admits_short_total", "load_failures_total", "backoff_shorts_total",       # v2.27
              "consecutive_failures", "last_load_failure", "backoff_remaining_s", "admit_short",
              "fail_backoff_s"):
        assert k in st, k
    assert st["enabled"] is True and st["need_mb"] == 64.0 and st["inflight"] is None
    assert st["admit_short"] is True and st["fail_backoff_s"] == 30.0 and st["backoff_remaining_s"] == 0.0
    json.dumps(st)


# ---------------------------------------------------------------- v2.27 recalibration (20261021)
# "Recalibration". The order>=9 count does not
# predict the driver's allocation; the last OBSERVED outcome does. Supply = telemetry + compaction
# trigger; a failed admitted cold load opens a box-wide backoff.

def test_v2261_defaults(ns):
    assert ns["_contig_bool"]("HELM_CONTIG_ADMIT_SHORT") is True
    assert ns["_contig_conf"]("HELM_CONTIG_FAIL_BACKOFF_S", float) == 30.0
    assert ns["_contig_conf"]("HELM_CONTIG_FAIL_BACKOFF_MAX_S", float) == 300.0
    st = ns["_CONTIG_STATE"]
    assert st["backoff_until_mono"] is None and st["consecutive_failures"] == 0 and st["force_compact"] is False


def test_short_supply_admits_the_single_serialised_attempt_by_default(ns):
    # live shape 20261021 20:00-21:51: Normal order>=9 == 0, compaction a no-op, 135 refusals
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert (ok, body, cold) == (True, None, True)
    assert clk.sleeps == []                                  # no 45 s wait: the attempt IS the test
    assert len(kern.runs) == 1                               # compaction still tried first
    ev = _ev(ns, "contig_gate")[0]
    assert ev["action"] == "admit_short" and ev["supply_mb"] == 0.0 and ev["compacted"] is True
    assert ev["waited_ms"] == 0 and ev["forced_compact"] is False
    st = ns["_CONTIG_STATE"]
    assert st["admits_cold_total"] == 1 and st["admits_short_total"] == 1 and st["admits_after_compact_total"] == 1
    assert st["shorts_total"] == 0 and _ev(ns, "contig_short") == []
    assert st["inflight"]["supply_mb"] == 0.0 and st["last_decision"]["action"] == "admit_short"


def test_short_supply_with_enough_supply_is_a_plain_admit(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=40))   # 80 MB, as 19:06 live
    ok, _, _ = _gate(ns, E2B, fleet=fleet, kern=kern)
    assert ok and _ev(ns, "contig_gate")[0]["action"] == "admit" and kern.runs == []
    assert ns["_CONTIG_STATE"]["admits_short_total"] == 0


def test_failed_cold_load_opens_backoff_refuses_then_recovers_with_forced_compaction(ns):
    ns["_conf"]["HELM_CONTIG_COMPACT_MIN_INTERVAL_S"] = "300"   # so only the FORCED compaction can run twice
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
    assert len(kern.runs) == 1
    # Ollama answered 500 ("Load failed" / CUDA error in ggml_cuda_init)
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
    st = ns["_CONTIG_STATE"]
    assert st["inflight"] is None and st["load_failures_total"] == 1 and st["consecutive_failures"] == 1
    assert st["backoff_until_mono"] == clk.t + 30.0 and st["force_compact"] is True
    done = _ev(ns, "contig_load_done")[0]
    assert done["failed"] is True and done["backoff_s"] == 30.0 and done["tracked"] is True
    lf = _ev(ns, "contig_load_failed")[0]
    assert lf["error_id"] == "HELM-MEM-CONTIG-LOAD-FAILED" and lf["status"] == 500 and lf["consecutive"] == 1
    assert st["last_load_failure"]["supply_at_admit_mb"] == 0.0
    # inside the backoff: refused at once, Retry-After = remaining, no compaction, no attempt
    clk.t += 10
    ok, body, cold = _gate(ns, E2B, agent="example-grader-score-v2", fleet=fleet, kern=kern, clock=clk)
    assert (ok, cold) == (False, False)
    assert body["error"] == "HELM_CONTIG_DEFER" and body["error_id"] == "HELM-MEM-CONTIG-SHORT"
    assert body["reason"] == "load_failed_backoff" and body["retry_after_ms"] == 20000
    assert body["last_failure"]["status"] == 500 and "retry storm" in body["message"]
    assert ns["_contig_headers"](body) == {"Retry-After": "20", "X-HELM-Contig": "deferred"}
    assert len(kern.runs) == 1 and clk.sleeps == []
    assert st["shorts_total"] == 1 and st["backoff_shorts_total"] == 1 and st["admits_cold_total"] == 1
    assert _ev(ns, "contig_short")[0]["reason"] == "load_failed_backoff"
    assert st["last_decision"]["reason"] == "load_failed_backoff"
    assert ns["_CONTIG_LOADER"].acquire(blocking=False); ns["_CONTIG_LOADER"].release()
    # backoff over: admitted again; compaction FORCED although the 300 s interval has not passed
    clk.t += 20
    ok, _, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert (ok, cold) == (True, True) and len(kern.runs) == 2
    ev = _ev(ns, "contig_gate")[-1]
    assert ev["action"] == "admit_short" and ev["compacted"] is True and ev["forced_compact"] is True
    assert st["force_compact"] is False
    # the load lands: breaker closes
    ns["_contig_load_done"](TINY, E2B, 200, clock=clk)
    assert st["consecutive_failures"] == 0 and st["backoff_until_mono"] is None
    assert _ev(ns, "contig_load_done")[-1]["failed"] is False and len(_ev(ns, "contig_load_failed")) == 1


def test_consecutive_failures_double_the_backoff_up_to_the_cap(ns):
    ns["_conf"]["HELM_CONTIG_FAIL_BACKOFF_MAX_S"] = "100"
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    seen = []
    for expect in (30.0, 60.0, 100.0, 100.0):
        assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
        ns["_contig_load_done"](TINY, E2B, None, clock=clk)          # exception path = failure
        st = ns["_CONTIG_STATE"]
        seen.append(st["last_load_failure"]["backoff_s"])
        assert st["backoff_until_mono"] == clk.t + expect
        clk.t += expect + 1
    assert seen == [30.0, 60.0, 100.0, 100.0]
    assert ns["_CONTIG_STATE"]["consecutive_failures"] == 4 and ns["_CONTIG_STATE"]["load_failures_total"] == 4


def test_ollama_busy_503_and_4xx_are_not_load_failures(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    for status in (503, 400, 200):
        assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
        ns["_contig_load_done"](TINY, E2B, status, clock=clk)
        st = ns["_CONTIG_STATE"]
        assert st["backoff_until_mono"] is None and st["consecutive_failures"] == 0, status
    assert st["load_failures_total"] == 0 and _ev(ns, "contig_load_failed") == []
    assert all(e["failed"] is False for e in _ev(ns, "contig_load_done"))


def test_untracked_failure_does_not_open_backoff(ns):
    # a 500 for a pair the gate never admitted (e.g. gate faulted and admitted blind) is logged, not acted on
    ns["_contig_load_done"](TINY, E2B, 500)
    st = ns["_CONTIG_STATE"]
    assert st["load_failures_total"] == 0 and st["backoff_until_mono"] is None
    assert _ev(ns, "contig_load_done")[0]["tracked"] is False and _ev(ns, "contig_load_done")[0]["failed"] is False


def test_backoff_zero_disables_the_breaker_but_still_counts(ns):
    ns["_conf"]["HELM_CONTIG_FAIL_BACKOFF_S"] = "0"
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
    st = ns["_CONTIG_STATE"]
    # breaker fully off: no backoff and no forced compaction (v2.27 review), counting stays
    assert st["load_failures_total"] == 1 and st["backoff_until_mono"] is None and st["force_compact"] is False
    assert _ev(ns, "contig_load_failed")[0]["backoff_s"] == 0.0
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True     # no refusal


def test_memory_critical_caller_still_bypasses_the_backoff(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
    ok, body, cold = _gate(ns, E2B, agent="example-memory", prio=2, fleet=fleet, kern=kern, clock=clk)
    assert (ok, body, cold) == (True, None, False) and ns["_CONTIG_STATE"]["backoff_shorts_total"] == 0


def test_admit_short_false_is_v226_exactly(ns):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "4"
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert (ok, cold) == (False, False) and body["reason"] == "contig_short" and body["retry_after_ms"] == 30000
    assert sum(clk.sleeps) >= 4.0 and ns["_CONTIG_STATE"]["admits_short_total"] == 0


def test_admit_short_false_and_backoff_zero_is_v226_after_a_failure_too(ns):
    # review v2.27 review: ADMIT_SHORT=false alone keeps the breaker; with FAIL_BACKOFF_S=0 a
    # failed admitted load changes nothing a v2.26 gate would not (no backoff, no forced compaction)
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"
    ns["_conf"]["HELM_CONTIG_FAIL_BACKOFF_S"] = "0"
    ns["_conf"]["HELM_CONTIG_COMPACT_MIN_INTERVAL_S"] = "300"
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=40))   # supply 80 MB >= 64
    clk = _Clock()
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
    clk.t += 1
    ok, body, cold = _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)
    assert (ok, body, cold) == (True, None, True)
    assert kern.runs == [] and _ev(ns, "contig_gate")[-1]["action"] == "admit"
    assert ns["_CONTIG_STATE"]["backoff_shorts_total"] == 0


def test_4xx_and_busy_503_do_not_reset_a_failure_run(ns):
    # review v2.27 review FIX-NOW: only a 2xx proves the load worked; a 400/404/503-busy never
    # reached the CUDA allocation and must not mask the escalation of a real failure run
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    st = ns["_CONTIG_STATE"]
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
    for status in (400, 404, 503):
        clk.t += 31
        assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
        ns["_contig_load_done"](TINY, E2B, status, clock=clk)
        assert st["consecutive_failures"] == 1, status
    clk.t += 1
    assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
    assert st["consecutive_failures"] == 2 and st["backoff_until_mono"] == clk.t + 60.0


def test_inflight_clear_and_backoff_arm_share_one_critical_section():
    # review v2.27 review FIX-NOW: a waiter must never see inflight cleared before the backoff is armed
    src = _func_src("_contig_load_done")
    assert src.count("with _CONTIG_LOCK") == 1, src


def test_three_consecutive_failures_page_once(ns, monkeypatch):
    ns["_conf"]["HELM_CONTIG_ALERT_ENABLED"] = "true"
    fired = []
    monkeypatch.setitem(sys.modules, "alertlib", types.SimpleNamespace(
        fire=lambda key, text, *a, **k: fired.append(text) or True))
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    clk = _Clock()
    for i in range(4):
        assert _gate(ns, E2B, fleet=fleet, kern=kern, clock=clk)[0] is True
        ns["_contig_load_done"](TINY, E2B, 500, clock=clk)
        assert len(fired) == (0 if i < 2 else 1), i          # 3rd pages, 4th inside the cooldown
        clk.t += ns["_CONTIG_STATE"]["last_load_failure"]["backoff_s"] + 1
    assert "3 consecutive" in fired[0] and "HELM-MEM-CONTIG-LOAD-FAILED" in fired[0]


def test_status_reports_backoff_remaining(ns):
    fleet, kern = _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi(o9=0))
    assert _gate(ns, E2B, fleet=fleet, kern=kern)[0] is True
    ns["_contig_load_done"](TINY, E2B, 500)                       # real monotonic clock
    st = ns["_contig_status"]()
    assert 25.0 < st["backoff_remaining_s"] <= 30.0 and st["consecutive_failures"] == 1
    assert st["fail_backoff_max_s"] == 300.0
    assert st["last_load_failure"]["status"] == 500 and st["load_failures_total"] == 1
    json.dumps(st)


# ---------------------------------------------------------------- wiring in the live source

def _func_src(name):
    tree = ast.parse(_src_path().read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(_src_path().read_text(), node)
    raise AssertionError(name)


def test_dispatch_calls_gate_for_every_local_tier_and_reports_outcome():
    src = _func_src("dispatch")
    assert "_contig_gate_admit" in src and "_contig_load_done" in src
    # the gate runs after memfit (which stays global-Ollama-only) and for pool tiers too
    assert src.index("_memfit_admit") < src.index("_contig_gate_admit")
    assert "base_url=_tier_base" in src.split("_contig_gate_admit", 1)[1][:400]
    assert '_contig_headers(_cg_body)' in src
    # review FIX-NOW 3: a contig refusal of a memfit-admitted cold load drops memfit's
    # pending RAM reservation before the 503 goes out
    refusal = src.split("if not _cg_ok:", 1)[1].split("return 503", 1)[0]
    assert '_memfit_pending_drop' in refusal and 'payload.get("_memfit_cold")' in refusal


def test_embed_handler_calls_gate_and_releases_slot_on_refusal():
    src = _func_src("_handle_embeddings")
    seg = src.split("_contig_gate_admit", 1)[1]
    assert "base_url=_embed_base" in seg[:300]
    assert "_WAITING_ROOM.release(model)" in seg[:1200] and "_contig_load_done" in seg


def test_pressure_state_publishes_contig():
    assert '"contig": (globals().get("_contig_status")' in _func_src("_pressure_state")


def test_source_compiles():
    compile(_src_path().read_text(), str(_src_path()), "exec")
