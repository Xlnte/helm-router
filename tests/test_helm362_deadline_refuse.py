"""HELM-362 (v3.6): refuse a deadline-carrying passenger HELM cannot admit in time; leave before
dispatch when the time left is under one service time (no ghost completions).

Same safety pattern as the other suites: functions are AST-extracted and exec'd in an isolated
namespace (test_helm_thermal_pressure's loader + test_lounge_hold's dispatch harness). Nothing
reaches :18790, :11434, a pool or Postgres.

Run:  python3 -m pytest tests/test_helm362_deadline_refuse.py -q
"""
import ast
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helm_thermal_pressure as T            # noqa: E402
import test_helm148_cloud_gate as H               # noqa: E402
import test_lounge_hold as L                      # noqa: E402

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())
_FUNCS = ("_deadline_refuse_enabled", "_deadline_refuse_num", "_deadline_unattainable_body", "_thermal_slot_mark_served",
          "_deadline_refuse_check")
_CONSTS = ("_DEADLINE_REFUSE_DEFAULTS", "_DEADLINE_UNATTAINABLE_ERROR")
_CONF_ON = {"HELM_DEADLINE_REFUSE_ENABLED": "true"}


def _add(ns):
    keep = [n for n in _TREE.body
            if (isinstance(n, ast.FunctionDef) and n.name in _FUNCS)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in _CONSTS for t in n.targets))]
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102
    return ns


@pytest.fixture
def ns(monkeypatch):
    for k in list(T.os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    n = _add(T._load_namespace())
    n["_priority_label"] = lambda p, a=None: f"P{int(p) if p else 6}"
    n["_lounge_left_calls"] = []
    n["_lounge_left"] = lambda lounge, where, reason="deadline": n["_lounge_left_calls"].append((lounge, where, reason))
    g = n["_THERMAL_GATE"] = n["ThermalGate"]()
    g.configure("GREEN", 6, None, 5, 50.0, backend_limits={"tiny": (6, None)})
    return n


def _prime(g, backend="tiny", ewma=45.0, samples=20):
    g._service_ewma[backend], g._service_n[backend] = ewma, samples


def _wait(g, pnum, seq, backend="tiny", memory=False):
    g._waiters.append([(0 if memory else 1, pnum, seq), pnum >= 5, backend])


def _dl(secs, explicit=True):
    return (time.monotonic() + secs, "header" if explicit else "default", explicit, float(secs))


# 1 ---------------------------------------------------------------------------------------
def test_estimate_counts_only_waiters_ranked_ahead(ns):
    g = ns["_THERMAL_GATE"]
    _prime(g)
    for i in range(10):
        _wait(g, 6, i)                    # 10 same-priority waiters, earlier arrivals
    _wait(g, 7, 10)                       # lower-ranked than a P6 newcomer: NOT ahead
    _wait(g, 6, 11, backend="ollama")     # other slot scope: NOT ahead
    est, ahead, limit, svc, n = g.estimate_wait_s(6, False, "tiny", min_samples=5)
    assert (ahead, limit, svc, n) == (10, 6, 45.0, 20)
    assert est == pytest.approx(82.5)     # (10 + 1) / 6 * 45
    est_hi, ahead_hi, *_ = g.estimate_wait_s(2, False, "tiny", min_samples=5)
    assert ahead_hi == 0 and est_hi == pytest.approx(7.5)     # a P2 jumps the whole P6 queue


# 2 ---------------------------------------------------------------------------------------
def test_red_limit_zero_uses_measured_zone_retry_after_not_division(ns):
    g = ns["_THERMAL_GATE"]
    g.configure("RED", 0, None, 5, 95.0, backend_limits={"tiny": (0, None)})
    est = g.estimate_wait_s(6, False, "tiny", min_samples=5)[0]
    assert est == float("inf")                            # the pure gate never calls thermal code
    ns["_conf"].update(_CONF_ON)
    ns["_thermal_retry_after_ms"] = lambda: (30000, "measured")
    tok, body = ns["_thermal_slot_acquire"]("app", 6, backend="tiny", deadline=_dl(10))
    assert tok is None and body["error"] == "HELM_DEADLINE_UNATTAINABLE"
    assert body["retry_after_ms"] == 30000 and body["retry_after_source"] == "thermal_zone_measured"


# 3 ---------------------------------------------------------------------------------------
def test_kill_switch_off_is_byte_identical(ns):
    g = ns["_THERMAL_GATE"]
    _prime(g)
    for i in range(50):
        _wait(g, 6, i)                    # estimate ~382 s >> the 5 s deadline
    seen = {}
    real = g.acquire

    def _acq(*a, **kw):
        seen["called"] = True
        return object(), None
    g.acquire = _acq
    tok, body = ns["_thermal_slot_acquire"]("app", 6, backend="tiny", deadline=_dl(5))
    assert seen == {"called": True} and body is None and tok is not None
    assert not [e for e in ns["_events"] if e.get("event") == "deadline_unattainable"]
    assert g.deadline_unattainable_total == 0 and ns["_lounge_left_calls"] == []
    g.acquire = real


# 4 ---------------------------------------------------------------------------------------
def test_unattainable_deadline_is_503_with_retry_after_and_takes_nothing(ns):
    g = ns["_THERMAL_GATE"]
    ns["_conf"].update(_CONF_ON)
    _prime(g)
    for i in range(30):
        _wait(g, 6, i)
    before = (g.snapshot()["inflight"], g.snapshot()["queued"])
    tok, body = ns["_thermal_slot_acquire"]("example-graph", 6, backend="tiny", deadline=_dl(100))
    assert tok is None
    assert (body["error"], body["status"], body["reason"], body["where"]) == (
        "HELM_DEADLINE_UNATTAINABLE", "deferred", "deadline_unattainable", "thermal_gate")
    assert body["estimated_wait_ms"] == body["retry_after_ms"] == int(31 / 6 * 45 * 1000)   # 232,500 > the 100 s left
    assert body["queued_ahead"] == 30 and body["limit"] == 6 and body["scope"] == "tiny"
    assert body["error_id"] == "HELM-LOUNGE-DEADLINE-UNATTAINABLE" and body["deadline_source"] == "header"
    assert body["deadline_s"] == 100.0 and 99.0 < body["remaining_s"] <= 100.0   # F-3: declared vs time left
    assert ns["_thermal_hold_headers"](body)["Retry-After"] == "232"   # existing helper: round(232.5)
    assert (g.snapshot()["inflight"], g.snapshot()["queued"]) == before            # nothing taken
    assert g.deadline_unattainable_total == 1 and g.deadline_unattainable_by_backend == {"tiny": 1}
    ev = [e for e in ns["_events"] if e.get("event") == "deadline_unattainable"]
    assert len(ev) == 1 and ev[0]["estimated_wait_ms"] == body["estimated_wait_ms"]
    assert ns["_lounge_left_calls"] == [("P6", "thermal_gate", "unattainable")]
    # an attainable deadline on the same queue is admitted as today
    g.acquire = lambda *a, **kw: (object(), None)
    assert ns["_thermal_slot_acquire"]("example-graph", 6, backend="tiny", deadline=_dl(570))[1] is None


# 5 ---------------------------------------------------------------------------------------
def test_memory_roster_and_no_deadline_are_never_refused(ns):
    g = ns["_THERMAL_GATE"]
    ns["_conf"].update(_CONF_ON)
    _prime(g)
    for i in range(50):
        _wait(g, 6, i)
    admitted = []
    g.acquire = lambda *a, **kw: admitted.append(kw.get("memory")) or (object(), None)
    assert ns["_thermal_slot_acquire"]("example-memory", 2, backend="tiny", deadline=_dl(1))[1] is None
    assert ns["_thermal_slot_acquire"]("example-graph", 6, backend="tiny", deadline=None)[1] is None
    assert admitted == [True, False] and g.deadline_unattainable_total == 0


# 6 ---------------------------------------------------------------------------------------
def test_too_few_samples_admits_and_counts_skip(ns):
    g = ns["_THERMAL_GATE"]
    ns["_conf"].update(_CONF_ON)
    _prime(g, samples=4)                                  # MIN_SAMPLES default 5
    for i in range(50):
        _wait(g, 6, i)
    g.acquire = lambda *a, **kw: (object(), None)
    tok, body = ns["_thermal_slot_acquire"]("example-graph", 6, backend="tiny", deadline=_dl(5))
    assert body is None and tok is not None
    assert g.deadline_refuse_skipped_no_estimate == 1 and g.deadline_unattainable_total == 0
    # the EWMA itself: release() measures held time, weights by alpha
    g2 = ns["ThermalGate"]()
    g2.configure("GREEN", 2, None, 5, 50.0)
    g2.service_alpha = 0.5
    t1, _ = g2.acquire(2, alive=lambda: False)
    g2._tokens[t1] = g2._tokens[t1][:3] + (time.monotonic() - 10.0, True)
    g2.release(t1)
    t2, _ = g2.acquire(2, alive=lambda: False)
    g2.mark_served(t2)
    g2._tokens[t2] = g2._tokens[t2][:3] + (time.monotonic() - 20.0, True)
    g2.release(t2)
    svc, n = g2.service_s("ollama")
    assert n == 2 and svc == pytest.approx(15.0, abs=0.2)   # 10 then 0.5*20 + 0.5*10


# 7 ---------------------------------------------------------------------------------------
def test_pre_dispatch_leaves_with_504_and_releases_both_slots(monkeypatch):
    for k in list(T.os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    n = L._dispatch_ns(monkeypatch)
    _add(n)
    n["_pressure_conf_num"] = lambda key, default, cast: cast(default)
    n["_conf"] = dict(_CONF_ON)
    g = n["_THERMAL_GATE"] = T._load_namespace()["ThermalGate"]()
    g.configure("GREEN", 6, None, 5, 50.0)
    _prime(g, backend="ollama", ewma=45.0, samples=20)
    n["_memfit_admit"] = lambda *a, **kw: (True, None, False)
    n["_contig_gate_admit"] = lambda *a, **kw: (True, None, False)
    called = []
    n["_call_ollama"] = lambda *a, **kw: called.append(1) or (200, {"ok": True})
    episodes, served = [], []
    n["_lounge_hold_episode_end"] = lambda payload, outcome: episodes.append(outcome)
    n["_thermal_slot_mark_served"] = lambda tok: served.append(tok)
    payload = L._payload(explicit_s=20.0)                 # 20 s left < one 45 s service time
    status, body = n["dispatch"](dict(H.LOCAL), payload, _monitor_ctx={"agent_id": "p5-app"})
    assert (status, body["error"], body["where"]) == (504, "HELM_DEADLINE", "pre_dispatch")
    assert called == []                                   # nothing ran
    assert n["_th"]["acq"] == n["_th"]["rel"] == 1        # thermal slot released
    assert n["_WAITING_ROOM"].admits == n["_WAITING_ROOM"].released == 1   # WaitingRoom slot released
    assert episodes == ["left"] and served == []          # F-4: left, not boarded; F-1: not a service sample
    # 60 s left >= one service time: dispatched as today, and the slot is marked served before the call
    status, _ = n["dispatch"](dict(H.LOCAL), L._payload(explicit_s=60.0), _monitor_ctx={"agent_id": "p5-app"})
    assert status == 200 and called == [1] and len(served) == 1 and episodes == ["left", "boarded"]


# 8 ---------------------------------------------------------------------------------------
def test_pressure_body_carries_scopes_and_unattainable_total(ns, tmp_path):
    # Pin the temperature: _pressure_state() reads thermal zones, and on a hot box (RED, limit 0) the live
    # sysfs reading made this test divide by zero. 50 C is GREEN on every threshold table.
    zone = tmp_path / "thermal_zone0" / "temp"
    zone.parent.mkdir()
    zone.write_text("50000\n")
    ns["_thermal_zone_files"] = lambda root=None: [zone]
    g = ns["_THERMAL_GATE"]
    _prime(g)
    for i in range(11):
        _wait(g, 6, i)
    g.note_deadline_unattainable("tiny")
    snap = g.snapshot()
    sc = snap["scopes"]["tiny"]
    assert (sc["limit"], sc["queued"], sc["service_ewma_s"]) == (6, 11, 45.0)
    assert sc["estimated_wait_s"] == pytest.approx(82.5)  # (0 inflight + 11) / 6 * 45
    assert snap["scopes"]["ollama"]["service_ewma_s"] is None and snap["scopes"]["ollama"]["estimated_wait_s"] is None
    ns["_thermal_backend_labels"] = lambda: ["tiny"]       # _pressure_state re-syncs the gate config
    p = ns["_pressure_state"]()
    pt = p["scopes"]["tiny"]                              # the zone limit may differ after the re-sync
    assert pt["estimated_wait_s"] == pytest.approx(11 / pt["limit"] * 45.0)
    assert p["deadline_unattainable_total"] == 1 and "box-wide" in p["max_concurrency_note"]
    src = _SRC.read_text()
    assert '"scopes": p.get("scopes")' in src             # the helm_pressure event carries it too


# 9 (review F-1) ----------------------------------------------------------------------
def test_release_without_boarding_is_not_a_service_sample(ns):
    g = ns["_THERMAL_GATE"]                               # the gate the public hook reaches
    _prime(g, backend="ollama", ewma=45.0, samples=20)
    t_leave, _ = g.acquire(6, alive=lambda: False)        # a pre_dispatch / memfit / hold leave: never marked
    g.release(t_leave)
    assert g.service_s("ollama") == (45.0, 20)            # the EWMA did not move toward 0
    t_ok, _ = g.acquire(6, alive=lambda: False)
    ns["_thermal_slot_mark_served"](t_ok)                 # the public hook, as dispatch() calls it
    g.release(t_ok)
    svc, n_after = g.service_s("ollama")
    assert n_after == 21 and svc == pytest.approx(0.8 * 45.0, abs=0.1)   # one ~0 s served sample at alpha 0.2
    ns["_thermal_slot_mark_served"](None)                 # None-safe
    ns["_thermal_slot_mark_served"](object())             # unknown token: no-op, never raises


# 10 (review F-2) ---------------------------------------------------------------------
def test_fault_in_refusal_check_falls_through_to_acquire_not_fail_open(ns):
    g = ns["_THERMAL_GATE"]
    ns["_conf"].update(_CONF_ON)
    _prime(g)
    acquired = []
    g.acquire = lambda *a, **kw: acquired.append(1) or (object(), None)

    def _boom(*a, **kw):
        raise RuntimeError("estimator broke")
    ns["_deadline_refuse_check"] = _boom
    errs_before = ns["_THERMAL"]["gate_errors"]
    tok, body = ns["_thermal_slot_acquire"]("example-graph", 6, backend="tiny", deadline=_dl(5))
    assert tok is not None and body is None and acquired == [1]    # queued as today, WITH a slot
    assert ns["_THERMAL"]["gate_errors"] == errs_before + 1
    ev = [e for e in ns["_events"] if e.get("event") == "thermal_gate_error"]
    assert ev and ev[-1]["op"] == "deadline_refuse"
