"""HELM-282 (v2.28): page-cache flush before compaction when a cold load is short of
order>=8 contiguous blocks, plus order-8 telemetry.

Same harness as test_helm266_contig_gate.py: the `_contig_*` functions are AST-extracted
from helm-proxy-v2.py and exec'd with fakes (fetch / read / run / sleep / clock / meminfo).
Nothing here reaches HELM, Ollama, /proc/sys/vm or alertlib. A test that does is a defect.

Run: /usr/bin/python3 -m pytest /srv/helm/tests/test_helm282_cache_flush.py -q
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_helm266_contig_gate import _Clock, _Ollamas, _ev, _load  # noqa: E402

TINY = "http://127.0.0.1:11535"
E2B = "huihui-e2b-16k"
COMPACT = ["sudo", "-n", "/usr/local/sbin/helm-compact-memory"]
FLUSH = ["sudo", "-n", "/usr/local/sbin/helm-flush-caches"]


@pytest.fixture
def ns(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    events = []
    n = _load(events)
    n["_events"] = events
    n["_conf"]["HELM_CONTIG_FLUSH_ENABLED"] = "true"      # the 266 fixture pins it off
    return n


def _bi8(o8=0, o9=0, o10=0):
    """buddyinfo text, HELM-280 20:02 shape (every low order full of fragments), orders
    8/9/10 of the Normal zone parameterised."""
    dma = "Node 0, zone      DMA     45     21     15     13      9      7      6     12     11      7      6      3      5     12\n"
    normal = (f"Node 0, zone   Normal 103558  27536  52880  46149  26698   2215    892   1554 "
              f"{o8:6d} {o9:6d} {o10:6d}      0      0      0\n")
    return dma + normal


class _Kernel:
    """Fake /proc/buddyinfo + BOTH helpers. `after_compact` / `after_flush` are the
    buddyinfo texts the fake kernel shows after each helper runs (None = no change)."""

    def __init__(self, text, after_compact=None, after_flush=None, flush_rc=0, flush_exc=None):
        self.text, self.after_compact, self.after_flush = text, after_compact, after_flush
        self.flush_rc, self.flush_exc = flush_rc, flush_exc
        self.runs = []
        self.mem = [{"MemFree": 6300.0, "Cached": 55800.0}, {"MemFree": 45600.0, "Cached": 28600.0}]
        self.mem_i = 0

    def read(self):
        return self.text

    def meminfo(self):
        m = self.mem[min(self.mem_i, len(self.mem) - 1)]
        self.mem_i += 1
        return m

    def run(self, cmd, timeout):
        self.runs.append((list(cmd), timeout))
        if list(cmd) == FLUSH:
            if self.flush_exc:
                raise self.flush_exc
            if self.flush_rc == 0 and self.after_flush is not None:
                self.text = self.after_flush
            return self.flush_rc, "" if self.flush_rc == 0 else "sudo: a password is required"
        if self.after_compact is not None:
            self.text = self.after_compact
        return 0, ""


def _gate(ns, kern, clock=None, model=E2B, agent="example-grader-extract"):
    clock = clock or _Clock()
    fleet = _Ollamas(**{"127.0.0.1:11535": {}})
    # route the flush's meminfo seam through the fake too (telemetry only)
    ns["_contig_read_meminfo"] = kern.meminfo
    return ns["_contig_gate_admit"](model, agent, 5, base_url=TINY, known_cold=None,
                                    fetch=fleet.fetch, read=kern.read, run=kern.run,
                                    sleep=clock.sleep, clock=clock)


# ---------------------------------------------------------------- telemetry

def test_parse_reports_order8_count(ns):
    sup = ns["_contig_parse_buddyinfo"](_bi8(o8=225, o9=3), 9, page_size=4096)
    assert sup["blocks_ge8"] == 228 and sup["blocks_ge_min"] == 3 and sup["supply_mb"] == 6.0
    assert ns["_contig_parse_buddyinfo"](_bi8(), 9, page_size=4096)["blocks_ge8"] == 0


def test_defaults(ns):
    assert ns["_contig_bool"]("HELM_CONTIG_FLUSH_ENABLED") is True
    assert ns["_contig_conf"]("HELM_CONTIG_FLUSH_MIN_INTERVAL_S", float) == 600.0
    assert ns["_contig_conf"]("HELM_CONTIG_FLUSH_MIN_BLOCKS8", int) == 32
    assert ns["_contig_conf"]("HELM_CONTIG_FLUSH_CMD").split() == FLUSH
    assert ns["_contig_conf"]("HELM_CONTIG_FLUSH_TIMEOUT_S", float) == 120.0


# ---------------------------------------------------------------- the HELM-280 scenario

def test_compaction_alone_leaves_zero_order8_then_flush_restores(ns):
    """20261027 20:02: order-8 = 0, compact_memory -> still 0, drop_caches+compact -> 225."""
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8(o8=225, o9=3))
    ok, body, cold = _gate(ns, kern)
    assert ok is True and body is None and cold is True
    assert kern.runs == [(COMPACT, 60.0), (FLUSH, 120.0)]          # compaction FIRST, flush only after it failed
    fl = _ev(ns, "contig_flush")
    assert len(fl) == 1
    f = fl[0]
    assert f["ok"] is True and f["rc"] == 0 and f["cmd"] == " ".join(FLUSH)
    assert f["blocks8_before"] == 0 and f["blocks8_after"] == 228
    assert f["supply_before_mb"] == 0.0 and f["supply_after_mb"] == 6.0
    assert f["memfree_before_mb"] == 6300.0 and f["memfree_after_mb"] == 45600.0
    assert f["cached_before_mb"] == 55800.0 and f["cached_after_mb"] == 28600.0
    g = _ev(ns, "contig_gate")[0]
    assert g["compacted"] is True and g["flushed"] is True and g["blocks_ge8"] == 228
    assert g["action"] == "admit_short"            # 6 MB order>=9 is still < need 64: admitted as v2.27 would
    st = ns["_contig_status"]()
    assert st["flushes_total"] == 1 and st["flush_errors_total"] == 0 and st["flush_skipped_total"] == 0
    assert st["admits_after_flush_total"] == 1 and st["last_flush"]["blocks8_after"] == 228
    assert st["flush_enabled"] is True and st["flush_min_blocks8"] == 32 and st["flush_min_interval_s"] == 600.0


def test_flush_that_restores_order9_supply_is_admit_after_flush(ns):
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8(o8=600, o9=40))   # 80 MB >= 64
    ok, _, _ = _gate(ns, kern)
    assert ok is True
    assert _ev(ns, "contig_gate")[0]["action"] == "admit_after_flush"
    assert ns["_contig_status"]()["admits_short_total"] == 0


def test_order8_plentiful_order9_short_compacts_but_never_flushes(ns):
    """R5 (20261021): order-9 == 0 with 692 order-8 blocks -> loads pass. No flush."""
    kern = _Kernel(_bi8(o8=692), after_compact=_bi8(o8=692))
    ok, _, _ = _gate(ns, kern)
    assert ok is True
    assert kern.runs == [(COMPACT, 60.0)]
    assert _ev(ns, "contig_flush") == [] and _ev(ns, "contig_flush_skipped") == []
    g = _ev(ns, "contig_gate")[0]
    assert g["action"] == "admit_short" and g["flushed"] is False and g["blocks_ge8"] == 692


def test_order8_low_triggers_even_when_order9_supply_meets_need(ns):
    """order>=9 supply 64 MB (32 blocks) but order>=8 total 32 - below MIN_BLOCKS8 only if
    it were < 32; raise MIN_BLOCKS8 to show the order-8 trigger is independent of NEED_MB."""
    ns["_conf"]["HELM_CONTIG_FLUSH_MIN_BLOCKS8"] = "64"
    kern = _Kernel(_bi8(o8=0, o9=32), after_compact=_bi8(o8=0, o9=32), after_flush=_bi8(o8=300, o9=32))
    ok, _, _ = _gate(ns, kern)
    assert ok is True
    assert kern.runs == [(COMPACT, 60.0), (FLUSH, 120.0)]
    assert _ev(ns, "contig_gate")[0]["action"] == "admit_after_flush"


def test_plenty_of_everything_touches_nothing(ns):
    kern = _Kernel(_bi8(o8=2204, o9=2612, o10=787))      # live 20261027 22:05 after reboot
    ok, _, _ = _gate(ns, kern)
    assert ok is True and kern.runs == []
    assert _ev(ns, "contig_gate")[0]["action"] == "admit"


# ---------------------------------------------------------------- rate limit

def test_flush_is_rate_limited_and_the_skip_is_logged_and_counted(ns):
    clk = _Clock()
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8())    # nothing helps
    _gate(ns, kern, clock=clk)
    assert [r[0] for r in kern.runs] == [COMPACT, FLUSH]
    clk.t += 120.0                                                        # > compact gap, < flush gap
    ns["_contig_load_done"](TINY, E2B, 200, clock=clk)                   # free the loader (2xx)
    _gate(ns, kern, clock=clk)
    assert [r[0] for r in kern.runs] == [COMPACT, FLUSH, COMPACT]         # compaction again, no second flush
    sk = _ev(ns, "contig_flush_skipped")
    assert len(sk) == 1 and sk[0]["reason"] == "rate_limit" and sk[0]["since_last_flush_s"] == 120.0
    assert sk[0]["min_interval_s"] == 600.0 and sk[0]["blocks_ge8"] == 0 and sk[0]["model"] == E2B
    st = ns["_contig_status"]()
    assert st["flushes_total"] == 1 and st["flush_skipped_total"] == 1
    assert "flush_next_allowed_in_s" in st          # real-clock derived (like backoff_remaining_s); value not asserted under the fake clock
    clk.t += 600.0
    ns["_contig_load_done"](TINY, E2B, 200, clock=clk)
    _gate(ns, kern, clock=clk)
    assert [r[0] for r in kern.runs][-1] == FLUSH                         # allowed again after the interval
    assert ns["_contig_status"]()["flushes_total"] == 2


def test_forced_compaction_after_failure_does_not_bypass_flush_interval(ns):
    clk = _Clock()
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8())
    _gate(ns, kern, clock=clk)                                            # compact + flush
    ns["_contig_load_done"](TINY, E2B, 500, clock=clk)                   # the load died -> force_compact
    clk.t += 31.0                                                         # past the 30 s backoff
    _gate(ns, kern, clock=clk)
    assert [r[0] for r in kern.runs] == [COMPACT, FLUSH, COMPACT]
    assert len(_ev(ns, "contig_flush_skipped")) == 1


# ---------------------------------------------------------------- kill switch

def test_flush_disabled_is_v227_exactly(ns):
    ns["_conf"]["HELM_CONTIG_FLUSH_ENABLED"] = "false"
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8(o8=500))
    ok, _, _ = _gate(ns, kern)
    assert ok is True and kern.runs == [(COMPACT, 60.0)]
    assert _ev(ns, "contig_flush") == [] and _ev(ns, "contig_flush_skipped") == []
    g = _ev(ns, "contig_gate")[0]
    assert g["flushed"] is False and g["action"] == "admit_short"
    assert ns["_contig_status"]()["flush_enabled"] is False


def test_flush_off_means_order8_alone_never_triggers_compaction(ns):
    ns["_conf"]["HELM_CONTIG_FLUSH_ENABLED"] = "false"
    kern = _Kernel(_bi8(o8=0, o9=40))                                     # 80 MB order>=9: v2.27 admits untouched
    ok, _, _ = _gate(ns, kern)
    assert ok is True and kern.runs == []


# ---------------------------------------------------------------- failure is loud (five-point rule)

@pytest.mark.parametrize("kw", [
    {"flush_rc": 1},                                                      # sudoers entry missing
    {"flush_exc": FileNotFoundError("sudo")},
    {"flush_exc": subprocess.TimeoutExpired("x", 120)},                   # sync hung
])
def test_flush_failure_is_logged_counted_and_gate_still_decides(ns, kw):
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8(o8=500), **kw)
    ok, _, _ = _gate(ns, kern)
    assert ok is True                                                     # admit_short, as v2.27
    err = _ev(ns, "contig_flush_error")
    assert len(err) == 1 and err[0]["ok"] is False and err[0]["error"]
    assert err[0]["blocks8_before"] == 0 and err[0]["blocks8_after"] == 0
    assert _ev(ns, "contig_flush") == []
    st = ns["_contig_status"]()
    assert st["flush_errors_total"] == 1 and st["flushes_total"] == 0
    assert st["last_flush"]["ok"] is False
    assert _ev(ns, "contig_gate")[0]["flushed"] is True                  # attempted; the outcome is on the flush line


def test_meminfo_unreadable_is_telemetry_only(ns):
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8(o8=225))
    kern.meminfo = lambda: None
    ok, _, _ = _gate(ns, kern)
    assert ok is True
    f = _ev(ns, "contig_flush")[0]
    assert f["ok"] is True and f["memfree_before_mb"] is None and f["cached_after_mb"] is None


def test_read_meminfo_parses_and_fails_closed(ns, tmp_path):
    p = tmp_path / "meminfo"
    p.write_text("MemTotal:       125000000 kB\nMemFree:         6451200 kB\nCached:         57139200 kB\nMemAvailable:   29696000 kB\n")
    assert ns["_contig_read_meminfo"](str(p)) == {"MemFree": 6300.0, "Cached": 55800.0, "MemAvailable": 29000.0}
    assert ns["_contig_read_meminfo"](str(tmp_path / "missing")) is None
    p.write_text("MemFree: lots\n")
    assert ns["_contig_read_meminfo"](str(p)) is None


# ---------------------------------------------------------------- refusal path keeps the numbers

def test_defer_body_carries_order8_and_flushed_when_admit_short_off(ns):
    ns["_conf"]["HELM_CONTIG_ADMIT_SHORT"] = "false"
    ns["_conf"]["HELM_CONTIG_WAIT_S"] = "0"
    kern = _Kernel(_bi8(), after_compact=_bi8(), after_flush=_bi8(o8=3))
    ok, body, cold = _gate(ns, kern)
    assert ok is False and cold is False
    assert body["error"] == "HELM_CONTIG_DEFER" and body["blocks_ge8"] == 3
    assert body["compacted"] is True and body["flushed"] is True
    s = _ev(ns, "contig_short")[0]
    assert s["flushed"] is True and s["blocks_ge8"] == 3


def test_helm334_sbin_dir_env_reaches_the_helper_commands(monkeypatch):
    """HELM-334: the installer pins HELM_SBIN_DIR in the unit; the proxy's default helper commands use it."""
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HELM_SBIN_DIR", "/x/sbin/")
    n = _load([])
    assert n["_contig_conf"]("HELM_CONTIG_COMPACT_CMD").split()[-1] == "/x/sbin/helm-compact-memory"
    assert n["_contig_conf"]("HELM_CONTIG_FLUSH_CMD").split()[-1] == "/x/sbin/helm-flush-caches"
