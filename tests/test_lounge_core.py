"""R2 O-3 (brief §3.2, §3.4, §3.10): lounge core A — passengers, deadline, telemetry.

lib/helm_lounge.py is imported as a plain module; proxy pieces are AST-extracted into
namespaces with fakes (the dispatch harness is test_helm148_cloud_gate's, extended with the
lounge helpers). Nothing here reaches :18790, :11434, a pool or Postgres."""
import ast
import collections
import itertools
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
from lib import helm_lounge as hl  # noqa: E402

import test_helm148_cloud_gate as H  # noqa: E402
from _proxy_paths import add_proxy_paths  # noqa: E402

_SRC = _REPO / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())


def _exec_into(ns, funcs=(), classes=(), consts=()):
    keep = [n for n in _TREE.body
            if (isinstance(n, ast.FunctionDef) and n.name in funcs)
            or (isinstance(n, ast.ClassDef) and n.name in classes)
            or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in consts
                                                  for t in n.targets))]
    got = {n.name for n in keep if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    assert got == set(funcs) | set(classes), sorted(set(funcs) | set(classes) - got)
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102
    return ns


_LOUNGE_FUNCS = ("_lounge_raw", "_lounge_flag", "_lounge_num", "_lounge_enabled",
                 "_lounge_count_source", "_lounge_deadline_finalize", "_lounge_dispatch_ctx",
                 "_lounge_left", "_lounge_deadline_body", "_live_track_set")
_LOUNGE_CONSTS = ("_LOUNGE_DEFAULTS", "_LOUNGE_STATS_LOCK", "_LOUNGE_STATS", "_LIVE_PRIORITIES",
                  "_LIVE_LOCK", "_LIVE_REQUESTS")


def _lounge_ns(events, memory=("example-memory",)):
    ns = {"os": __import__("os"), "time": time, "threading": threading,
          "_collections": collections, "_conf": {}, "_helm_lounge": hl,
          "log_line": lambda ev: events.append(dict(ev)),
          "_conf_bad_value": lambda k, v, d, e: d,
          "_is_memory_critical_caller": lambda a: a in memory,
          "_priority_label": lambda p, a=None: f"P{int(p) if p else 6}"}
    return _exec_into(ns, funcs=_LOUNGE_FUNCS, consts=_LOUNGE_CONSTS)


# ---------------------------------------------------------------- 1. state machine ----

def test_passenger_illegal_transition_raises():
    p = hl.Passenger(priority=2)
    assert (p.state, p.lounge) == ("arrived", "P2")
    for s in ("queued", "boarded", "held", "queued", "boarded", "served"):
        hl.transition(p, s)
    with pytest.raises(hl.IllegalTransition):
        hl.transition(p, "queued")                      # served is terminal
    assert p.state == "served"                          # unchanged by the refused move
    b = hl.Passenger(kind=hl.BAG, priority=7)
    assert b.state == "submitted"
    with pytest.raises(hl.IllegalTransition):
        hl.transition(b, "served")                      # a bag cannot skip boarding
    hl.transition(b, "queued")
    hl.transition(b, "cancelled")
    with pytest.raises(hl.IllegalTransition):
        hl.transition(b, "queued")


# ------------------------------------------------------------------ 2. deadline parse ----

@pytest.mark.parametrize("bad", ["soon", "-5", "0.5", "86401", "nan", "inf", True])
def test_deadline_precedence_and_bad_value(bad):
    now = 1000.0
    # header wins over body; both explicit
    assert hl.parse_deadline({"x-helm-deadline-s": "30"}, {"deadline_s": 60}, False, now=now) \
        == (1030.0, "header", True)
    assert hl.parse_deadline({}, {"deadline_s": 60}, False, now=now) == (1060.0, "body", True)
    # absent / 0 -> default (bounds the wait only: explicit False)
    assert hl.parse_deadline(None, {}, False, now=now) == (1900.0, "default", False)
    assert hl.parse_deadline({"X-HELM-Deadline-S": "0"}, {}, False, now=now) == (1900.0, "default", False)
    # malformed anywhere -> the default + source bad_value (never a silent explicit value)
    assert hl.parse_deadline({"X-HELM-Deadline-S": bad}, {"deadline_s": 60}, False, now=now) \
        == (1900.0, "bad_value", False)
    assert hl.parse_deadline({}, {"deadline_s": bad}, False, now=now) == (1900.0, "bad_value", False)


def test_memory_caller_has_no_default_deadline():
    # lib: memory roster -> no default deadline (operator ruling C); an explicit one is honoured
    assert hl.parse_deadline({}, {}, True, now=5.0) == (None, "none", False)
    assert hl.parse_deadline({}, {"deadline_s": 30}, True, now=5.0) == (35.0, "body", True)
    # proxy: do_POST saw no identity (untagged /v1) and stamped the 900 s default; the chain
    # start re-derives it for the RESOLVED caller "example-memory" -> no deadline at all.
    events = []
    ns = _lounge_ns(events)
    payload = {"_helm_deadline": (5.0 + 900, "default", False, 900.0),
               "_helm_passenger": {"ticket": "t", "kind": "live", "arrived_mono": 5.0}}
    ns["_lounge_deadline_finalize"](payload, "example-memory")
    assert payload["_helm_deadline"] == (None, "none", False, None)
    ns["_lounge_deadline_finalize"](payload, "p5-app")       # idempotent: once per request
    assert payload["_helm_deadline"] == (None, "none", False, None)
    other = {"_helm_deadline": (5.0 + 900, "default", False, 900.0),
             "_helm_passenger": {"ticket": "u", "kind": "live", "arrived_mono": 5.0}}
    ns["_lounge_deadline_finalize"](other, "p5-app")
    assert other["_helm_deadline"] == (905.0, "default", False, 900.0)
    assert ns["_LOUNGE_STATS"]["deadline_sources"] == {"none": 1, "default": 1}


def test_reserved_keys_stripped_from_caller():
    ns = _exec_into({}, funcs=("_strip_reserved_grant_keys", "_wr_wait_reset"),
                    consts=("_RESERVED_GRANT_KEYS", "_WR_PAYLOAD_KEYS", "_WR_REQUEST_KEYS"))
    lounge = ("_helm_deadline", "_helm_passenger", "_helm_hold_ok")
    body = {"messages": [], **{k: "forged" for k in lounge}}
    assert ns["_strip_reserved_grant_keys"](body) == sorted(lounge)
    assert body == {"messages": []}
    assert set(lounge) <= set(ns["_WR_PAYLOAD_KEYS"])        # never on the wire
    # the chain-start reset keeps what the HANDLER stamped (one deadline per request) and
    # drops the per-tier hold flag
    payload = {"_helm_deadline": (1.0, "header", True, 3.0), "_helm_passenger": {"ticket": "t"},
               "_helm_hold_ok": True, "_hold_ms": 5}
    ns["_wr_wait_reset"](payload)
    assert set(payload) == {"_helm_deadline", "_helm_passenger"}
    # do_POST stamps every lounge path once, after the strip
    src = _SRC.read_text()
    post = ast.get_source_segment(src, next(n for n in ast.walk(_TREE)
                                            if isinstance(n, ast.FunctionDef) and n.name == "do_POST"))
    assert post.index("_strip_reserved_grant_keys(body)") < post.index("_lounge_stamp(body, self.headers)")


# ------------------------------------------------------------- 5. thermal mapping ----

def _thermal_ns(events):
    ns = {"threading": threading, "itertools": itertools, "time": time,
          "log_line": lambda ev: events.append(dict(ev)),
          "_THERMAL_STATE_LOCK": threading.Lock(), "_THERMAL": {"gate_errors": 0},
          "_thermal_wake_sampler": lambda reason=None: None,
          "_is_memory_critical_caller": lambda a: False,
          "_client_gone_body": lambda *a, **kw: {"error": "CLIENT_GONE"}}
    _exec_into(ns, funcs=("_prio_num", "_thermal_slot_acquire"), classes=("ThermalGate",))
    ns.update({k: v for k, v in _lounge_ns(events).items() if k.startswith(("_lounge", "_LOUNGE",
                                                                            "_helm_lounge", "_priority_label"))})
    gate = ns["ThermalGate"]()
    gate.configure("GREEN", 0, None, 5, 50.0)              # limit 0: nobody is admitted
    ns["_THERMAL_GATE"] = gate
    return ns, gate


def test_thermal_deadline_maps_to_504_not_admit():
    events = []
    ns, gate = _thermal_ns(events)
    dl = (time.monotonic() + 0.2, "header", True, 0.2)
    out = {}
    tok, body = ns["_thermal_slot_acquire"]("p5-app", 5, deadline=dl, seq_out=out)
    assert tok is None and body is not None                 # NOT (None, None) = fail-open admit
    assert (body["error"], body["error_id"], body["where"], body["lounge"]) == \
        ("HELM_DEADLINE", "HELM-LOUNGE-DEADLINE", "thermal_gate", "P5")
    assert body["waited_ms"] >= 150 and body["deadline_source"] == "header"
    assert ns["_THERMAL"]["gate_errors"] == 0               # not absorbed as a gate fault
    snap = gate.snapshot()
    assert (snap["inflight"], snap["queued"], snap["deadline_total"]) == (0, 0, 1)
    assert "thermal_seq" in out
    assert [e["event"] for e in events] == ["lounge_left"]
    assert ns["_LOUNGE_STATS"]["left"]["P5"] == {"deadline:thermal_gate": 1}


# ------------------------------------------------------------------- 6. WR deadline ----

def _wr_ns():
    ns = {"threading": threading, "itertools": itertools, "time": time,
          "_collections": collections, "log_line": lambda ev: None}
    return _exec_into(ns, funcs=("_prio_num", "_wr_wait_record", "_wr_wait_fields"),
                      classes=("WaitingRoom",), consts=("_WR_WAIT_RECORD_FAULT_LOGGED",))


def test_wr_deadline_outcome_takes_no_slot():
    ns = _wr_ns()
    room = ns["WaitingRoom"](cap=1)
    assert room.admit("m", 2) is True                      # the one slot is taken
    t0 = time.monotonic()
    out = room.admit("m", 5, deadline_mono=t0 + 0.15, seq_out={})   # real-clock: the code under test reads time.monotonic() itself
    assert out == "deadline"                               # a string: callers test it explicitly
    snap = room.snapshot()
    assert (snap["inflight"], snap["waiting"], snap["deadline_total"]) == ({"m": 1}, 0, 1)
    payload = {}
    ns["_wr_wait_record"](payload, t0, out)
    assert payload["_wr_admit"] == "deadline"              # never read as "clean" (truthy string)
    assert ns["_wr_wait_fields"](payload)["wr_admit"] == "deadline"
    room.release("m")
    assert room.snapshot()["inflight"] == {}


# ------------------------------------------------ 7-8. dispatch + fallback (148 harness) ----

LOCAL = {"key": "LOCAL_MID", "provider": "ollama", "model": "gemma-local"}


@pytest.fixture
def dns(monkeypatch):
    n = H._load(monkeypatch)
    events = n["_events"]
    lg = _lounge_ns(events)
    for k in _LOUNGE_FUNCS + _LOUNGE_CONSTS + ("_helm_lounge", "_is_memory_critical_caller"):
        n[k] = lg[k]
    n["_priority_label"] = lg["_priority_label"]
    n.update({"datetime": datetime, "timezone": timezone,
              "_tier_timeout_s": lambda spec, model: 900})
    return n


def test_deadline_504_is_terminal_in_fallback(dns):
    hold = dns["_lounge_deadline_body"]("thermal_gate", 900000, (0.0, "default", False, 900.0),
                                        6, "p6-app")
    dns["_thermal_slot_acquire"] = lambda *a, **kw: (None, dict(hold))
    chain = [("LOCAL_MID", LOCAL), ("CLOUD_FREE", H.FREE)]
    payload = H._payload("p6-app", 6, grant="llm_access")
    status, resp, key, _spec, attempts = dns["_dispatch_with_fallback"](chain, payload, "t", "p6-app")
    assert (status, resp["error"], key, attempts) == (504, "HELM_DEADLINE", "LOCAL_MID", 1)
    assert dns["_calls"] == []                             # no Ollama, no cloud tier walked to
    assert not any(e.get("event") == "tier_failed" for e in dns["_events"])


def test_explicit_deadline_bounds_call_default_does_not(dns):
    seen = []

    def _ollama(model, payload, base_url=None, timeout_s=None):
        seen.append(timeout_s)
        return 200, {"ok": True}
    dns["_call_ollama"] = _ollama                          # lounge on: HELM_LOUNGE_ENABLED default true
    now = time.monotonic()
    explicit = H._payload("p5-app", 5, _helm_deadline=(now + 30, "header", True, 30.0),
                          _helm_passenger={"ticket": "a", "kind": "live", "arrived_mono": now})
    default = H._payload("p5-app", 5, _helm_deadline=(now + 900, "default", False, 900.0),
                         _helm_passenger={"ticket": "b", "kind": "live", "arrived_mono": now})
    assert dns["dispatch"](dict(LOCAL), explicit, _monitor_ctx={"agent_id": "p5-app"})[0] == 200
    assert dns["dispatch"](dict(LOCAL), default, _monitor_ctx={"agent_id": "p5-app"})[0] == 200
    assert 28 <= seen[0] <= 30 and seen[1] == 900          # only the explicit deadline shortens the call
    assert explicit["_boarded_at"] and explicit["_ollama_timeout_s"] == seen[0]
    # an explicit deadline that cut the call short is a terminal 504 where=ollama_call
    dns["_call_ollama"] = lambda *a, **kw: (502, {"error": "ollama_unreachable: timed out",
                                                  "error_id": "HELM-OLLAMA-CALL-TIMEOUT"})
    cut = H._payload("p5-app", 5, _helm_deadline=(time.monotonic() + 20, "header", True, 20.0),
                     _helm_passenger={"ticket": "c", "kind": "live", "arrived_mono": now})
    status, body = dns["dispatch"](dict(LOCAL), cut, _monitor_ctx={"agent_id": "p5-app"})
    assert (status, body["error"], body["where"], body["timeout_s"]) == (504, "HELM_DEADLINE", "ollama_call", 19)
    assert dns["_WAITING_ROOM"].released == 3              # every attempt released its WR slot


# --------------------------------------------------------------------- 9. seq reuse ----

def test_seq_reuse_keeps_order():
    ns = _wr_ns()
    room = ns["WaitingRoom"](cap=1)
    assert room.admit("m", 5) is True                      # holder
    out = {}
    assert room.admit("m", 5, deadline_mono=time.monotonic() + 0.05, seq_out=out) == "deadline"
    first_seq = out["wr_seq"]                              # passenger X arrived first, then left the WR
    order = []

    def _wait(name, **kw):
        assert room.admit("m", 5, **kw) is True
        order.append(name)

    ty = threading.Thread(target=_wait, args=("Y",))       # Y arrives after X: a later seq
    ty.start()
    while room.snapshot()["waiting"] < 1:
        time.sleep(0.01)
    tx = threading.Thread(target=_wait, args=("X",), kwargs={"seq": first_seq})   # X re-enters
    tx.start()
    while room.snapshot()["waiting"] < 2:
        time.sleep(0.01)
    room.release("m")                                      # one slot frees: X keeps its place
    while not order:
        time.sleep(0.01)
    room.release("m")
    tx.join(5)
    ty.join(5)
    assert order == ["X", "Y"]
    # ThermalGate: the reused seq is the rank tuple's arrival field
    tg = _exec_into({"threading": threading, "itertools": itertools, "time": time},
                    funcs=("_prio_num",), classes=("ThermalGate",))["ThermalGate"]()
    o = {}
    tok, _ = tg.acquire(5, seq=3, seq_out=o)
    assert tok is not None and o == {"thermal_seq": 3}


# ---------------------------------------------------- 10. /requests-by-priority unchanged ----

def test_requests_by_priority_output_unchanged(tmp_path):
    import test_helm_bypriority as B

    class _FrozenTime:
        @staticmethod
        def monotonic():
            return 500.0

        time = staticmethod(time.time)

    bodies = []
    for lounge in (False, True):
        ns = B._load_ns(str(tmp_path / "route.jsonl"))
        ns["time"] = _FrozenTime
        ns["_isolation_model_key"] = lambda m: m.split(":")[0]
        payload = {"agent_id": "example-crawler", "priority": 3}
        if lounge:   # R2 O-3: the extended registry entry (C-16)
            payload["_helm_passenger"] = {"ticket": "t1", "kind": "live", "arrived_mono": 1.0,
                                          "thermal_seq": 7, "wr_seq": 9}
        r1 = ns["_live_track_start"](payload, "qwen:35b", {"key": "LOCAL_HEAVY"})
        ns["_live_track_start"]({"agent_id": "cabinet"}, "e2b", {"key": "LOCAL_MID"})
        ns["_live_track_admitted"](r1)
        if lounge:
            entry = ns["_LIVE_REQUESTS"][r1]
            assert (entry["lounge_state"], entry["model_key"], entry["wr_seq"]) == ("boarded", "qwen", 9)
        body = ns["_requests_by_priority_body"](60)
        body.pop("ts")
        bodies.append(json.dumps(body, sort_keys=True))
    assert bodies[0] == bodies[1]
