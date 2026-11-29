"""HELM-314 (v3.1) contig gate part: zero-supply compaction, gate skip reasons, bounded short wait.

Reuses the fakes of test_helm266_contig_gate.py (AST-extracted functions, fake fleet / kernel /
clock); nothing here reaches HELM (:18790), Ollama or the kernel. The affinity tests are not
written yet (affinity is on hold pending the operator).

Run: /usr/bin/python3 -m pytest tests/test_helm314_affinity_contig.py -q
"""
from __future__ import annotations

import os
import sys


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_helm266_contig_gate import (  # noqa: E402,F401  (ns is a fixture re-export)
    E2B, HEAVY, TINY, _Clock, _Kernel, _Ollamas, _bi, _ev, _gate, ns)


def _setup(ns, since=22.0):
    clock = _Clock()
    ns["_CONTIG_STATE"]["last_compact_mono"] = clock.t - since
    return clock, _Ollamas(**{"127.0.0.1:11535": {}}), _Kernel(_bi())


def test_zero_supply_bypasses_compact_interval(ns):
    clock, fleet, kern = _setup(ns)
    ok, body, cold = _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    assert ok and cold and len(kern.runs) == 1
    comp = _ev(ns, "contig_compact")[0]
    assert comp["interval_bypassed"] is True
    gate = _ev(ns, "contig_gate")[0]
    assert gate["compact_skipped"] is None and gate["interval_bypassed"] is True
    assert gate["since_last_compact_s"] == 22.0
    assert ns["_CONTIG_STATE"]["compact_interval_bypassed_total"] == 1


def test_zero_supply_flag_off_skips_and_explains(ns):
    ns["_conf"]["HELM_CONTIG_ZERO_SUPPLY_COMPACT"] = "false"
    clock, fleet, kern = _setup(ns)
    ok, body, cold = _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    assert ok and cold and kern.runs == []
    gate = _ev(ns, "contig_gate")[0]
    assert gate["action"] == "admit_short" and gate["compact_skipped"] == "rate_limit"
    assert abs(gate["since_last_compact_s"] - 22.0) < 0.5
    assert gate["flush_skipped"] == "disabled" and gate["interval_bypassed"] is False


def test_nonzero_supply_inside_interval_still_rate_limited(ns):
    # regression: only blocks_ge_min == 0 bypasses; a low-but-nonzero supply keeps the interval
    clock, fleet, _ = _setup(ns)
    kern = _Kernel(_bi(o9=3))   # 6 MB < 64 MB need, blocks_ge_min 3
    ok, _, _ = _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    assert ok and kern.runs == []
    assert _ev(ns, "contig_gate")[0]["compact_skipped"] == "rate_limit"


def test_short_wait_default_off_and_only_batch_priorities(ns):
    ns["_conf"]["HELM_CONTIG_SHORT_WAIT_S"] = "10"
    clock, fleet, kern = _setup(ns)
    ok, _, _ = _gate(ns, E2B, prio=3, fleet=fleet, kern=kern, clock=clock)   # P3 never waits
    g = _ev(ns, "contig_gate")[0]
    assert ok and g["action"] == "admit_short" and g["waited_ms"] == 0
    assert ns["_CONTIG_STATE"]["short_waits_total"] == 0


def test_short_wait_p6_admits_after_wait_when_supply_arrives(ns):
    ns["_conf"]["HELM_CONTIG_SHORT_WAIT_S"] = "10"
    clock, fleet, kern = _setup(ns)
    reads = {"n": 0}
    real = kern.read

    def read():   # supply appears on the 3rd read inside the wait (read 1 gate, 2 after compact)
        reads["n"] += 1
        return _bi(o9=40) if reads["n"] >= 4 else real()
    kern.read = read
    ok, _, cold = _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    g = _ev(ns, "contig_gate")[0]
    assert ok and cold and g["action"] == "admit_after_wait" and g["waited_ms"] > 0
    assert ns["_CONTIG_STATE"]["short_wait_recovered_total"] == 1


def test_short_wait_p6_times_out_admit_short_and_unreadable_fails_open(ns):
    ns["_conf"]["HELM_CONTIG_SHORT_WAIT_S"] = "4"
    clock, fleet, kern = _setup(ns)
    ok, _, _ = _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    g = _ev(ns, "contig_gate")[0]
    assert ok and g["action"] == "admit_short" and g["waited_ms"] >= 4000
    # failure path: buddyinfo unreadable mid-wait -> contig_fault, admitted (reporting boundary)
    ns["_CONTIG_STATE"]["inflight"] = None
    ns["_CONTIG_STATE"]["last_compact_mono"] = clock.t - 22
    n = {"i": 0}

    def read():
        n["i"] += 1
        return _bi() if n["i"] <= 2 else ""
    kern.read = read
    ok, _, _ = _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    assert ok and _ev(ns, "contig_fault") and ns["_CONTIG_STATE"]["faults_total"] == 1


def test_load_done_carries_admit_action(ns):
    clock, fleet, kern = _setup(ns)
    _gate(ns, E2B, prio=6, fleet=fleet, kern=kern, clock=clock)
    ns["_contig_load_done"](TINY, E2B, 200, clock=clock)
    assert _ev(ns, "contig_load_done")[0]["admit_action"] == "admit_short"
