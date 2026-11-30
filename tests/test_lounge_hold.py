"""R2 O-4 (brief §3.3 I1-I10, §3.6; closes HELM-272): hold-in-lounge + ordered hold pass.

Hold functions are AST-extracted from helm-proxy-v2.py into namespaces with fakes; dispatch()
and _dispatch_with_fallback() run for real in test_helm148_cloud_gate's harness. Deterministic
fakes for memfit/contig/the clock where it matters. Nothing reaches :18790, :11434, a pool or
Postgres."""
import ast
import itertools
import random
import sys
import threading
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
from lib import helm_lounge as hl  # noqa: E402

import test_helm148_cloud_gate as H  # noqa: E402
from _proxy_paths import add_proxy_paths  # noqa: E402
from _clock import whole_second_now  # noqa: E402  HELM-495 C9

_SRC = _REPO / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())
GB = 1024 ** 3

_CORE = ("_lounge_raw", "_lounge_flag", "_lounge_num", "_lounge_enabled", "_lounge_count_source",
         "_lounge_deadline_finalize", "_lounge_dispatch_ctx", "_lounge_left", "_lounge_deadline_body",
         "_live_track_set")
_HOLD = ("_lounge_hold_count", "_lounge_hold_wake", "_lounge_hold_eligible", "_lounge_retry_s",
         "_lounge_hold_budget_s", "_lounge_hold_reason_ok", "_lounge_attainable", "_lounge_hold_entry",
         "_lounge_yield_check", "_lounge_hold_has_better", "_lounge_release_done", "_lounge_hold_episode_end",
         "_lounge_log_unheld_defer", "_lounge_hold_end_response", "_lounge_hold_wait", "_lounge_hold_pass",
         "_lounge_hold_alarms", "_lounge_hold_thread_alive", "_lounge_waiting_for", "_lounge_contig_free",
         "_memfit_headers", "_contig_headers", "_alertlib_ensure_path")
_CONSTS = ("_LOUNGE_DEFAULTS", "_LOUNGE_STATS_LOCK", "_LOUNGE_STATS", "_LIVE_PRIORITIES", "_LIVE_LOCK",
           "_LIVE_REQUESTS", "_LOUNGE_HOLD_LOCK", "_LOUNGE_HELD", "_LOUNGE_HOLD_EVENT", "_LOUNGE_HOLD_THREAD",
           "_LOUNGE_HOLD_MEMFIT_REASONS", "_LOUNGE_HOLD_CONTIG_REASONS", "_LOUNGE_HOLD_STRICT_REASONS",
           "_LOUNGE_HOLD_STATE")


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


def _hold_ns(ns=None, conf=None):
    events = ns["_events"] if ns is not None else []
    ns = ns if ns is not None else {}
    ns.update({"os": __import__("os"), "sys": sys, "time": time, "threading": threading,
               "_collections": __import__("collections"), "_conf": dict(conf or {}), "_helm_lounge": hl,
               "log_line": lambda ev: events.append(dict(ev)), "_events": events,
               "_conf_bad_value": lambda k, v, d, e: d,
               "_is_memory_critical_caller": lambda a: a in ("example-memory", "example-memory-index-canon"),
               "_priority_label": lambda p, a=None: f"P{int(p) if p else 6}",
               "_isolation_model_key": lambda m: str(m).lower(),
               "_memfit_layer_for": lambda base, backend: backend or "ollama",
               "_memfit_conf": lambda k, cast=str: 30.0,
               "_client_gone_body": lambda where, waited, *a, **kw: {"error": "CLIENT_GONE", "where": where},
               "_CONTIG_LOADER": threading.Lock(), "_CONTIG_LOCK": threading.Lock(),
               "_CONTIG_STATE": {"inflight": None}, "_tg_send_presi": lambda t: True})
    _exec_into(ns, funcs=_CORE + _HOLD + ("_prio_num",), consts=_CONSTS)
    return ns


def _entry(ns, pri, seq, model="qwen:35b", kind="memfit", layer="ollama", reason="no_fit", ticket=None):
    e = {"ticket": ticket or f"t-{pri}-{seq}", "kind": kind, "model": model, "model_key": model.lower(),
         "layer": layer, "base_url": None, "backend": None, "agent_id": f"p{pri}-app", "priority": pri,
         "pnum": pri, "seq": seq, "defer": {"reason": reason, "gates": [reason]}, "attainable": True,
         "last_pre": None, "event": threading.Event(), "since": time.monotonic(), "rechecks": 0,
         "unattainable_logged": False,
         "body": {"error": "HELM_MEMFIT_DEFER", "reason": reason, "gates": [reason], "retry_after_ms": 30000}}
    return e


def _mem_decide(avail_gb, need_gb, resident=()):
    """decide(entry, reserved) with a fixed free memory and per-model need (GiB)."""
    def decide(e, reserved):
        if e["model_key"] in resident:
            return {"action": "resident"}
        need = need_gb[e["model_key"]] * GB
        if avail_gb * GB - reserved >= need:
            return {"action": "fits", "need_bytes": need}
        return {"action": "defer", "reason": "no_fit", "gates": ["no_fit"], "blocking": [],
                "evictable": [], "pending_bytes": 0, "shortfall_bytes": need - (avail_gb * GB - reserved)}
    return decide


def _payload(explicit_s=None, default_s=900.0, hold_ok=True, agent="p5-app", pri=5):
    now = time.monotonic()
    dl = ((now + explicit_s, "header", True, explicit_s) if explicit_s is not None
          else (now + default_s, "default", False, default_s))
    return {"agent_id": agent, "priority": pri, "_helm_hold_ok": hold_ok, "_helm_deadline": dl,
            "_helm_passenger": {"ticket": "tk", "kind": "live", "arrived_mono": now, "thermal_seq": 4}}


# -------------------------------------------------------------- ordered pass (I1) ----

def test_hold_pass_releases_p2_before_p6():
    ns = _hold_ns()
    p6 = _entry(ns, 6, 1, model="big-a")         # arrived FIRST
    p2 = _entry(ns, 2, 5, model="big-b")         # better priority, arrived later
    released = ns["_lounge_hold_pass"]([p6, p2], _mem_decide(40, {"big-a": 30, "big-b": 30}), strict=False)
    assert released == [p2["ticket"]] and p2["event"].is_set() and not p6["event"].is_set()
    assert p6["defer"]["reason"] == "no_fit"     # P2's 30 GiB was reserved before P6's check


def test_newcomer_yields_to_better_held(monkeypatch):
    ns = _hold_ns()
    held = _entry(ns, 2, 3)
    held["last_pre"] = "fits"
    ns["_LOUNGE_HELD"][held["ticket"]] = held
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 5)("ollama") is True     # P5 newcomer yields
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 1)("ollama") is False    # a P1 does not
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 5)("embed") is False     # other layer
    held["last_pre"] = "defer"
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 5)("ollama") is False    # held one would not fit
    # review R-1 (I1): the pass RELEASES the P2 (pre-check fits). Until its re-entry memfit returns,
    # the claim stands: a P5 newcomer still yields; the pass and the waiting count skip it.
    held["last_pre"] = "fits"
    held["state"], held["released_mono"] = "released", time.monotonic()
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 5)("ollama") is True     # released, re-entering
    assert ns["_lounge_hold_pass"]([held], _mem_decide(40, {"qwen:35b": 30}), strict=False) == []
    assert ns["_lounge_waiting_for"]("qwen:35b") == 0
    ns["_lounge_release_done"]({"ticket": held["ticket"]})                         # re-entry memfit returned
    assert held["ticket"] not in ns["_LOUNGE_HELD"]
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 5)("ollama") is False
    # ... and a released claim whose re-entry never reached memfit lapses after the grace
    ns["_LOUNGE_HELD"][held["ticket"]] = held
    held["released_mono"] = time.monotonic() - 61.0                                # default grace 60 s
    assert ns["_lounge_yield_check"]({"thermal_seq": 9}, 5)("ollama") is False
    # _lounge_release_done never removes a HELD (not released) entry
    held2 = _entry(ns, 2, 4, ticket="t-held")
    ns["_LOUNGE_HELD"]["t-held"] = held2
    ns["_lounge_release_done"]({"ticket": "t-held"})
    assert "t-held" in ns["_LOUNGE_HELD"]
    ns["_LOUNGE_HELD"].clear()
    # memfit_admit: a fits decision becomes defer yield_to_held, no reservation, no memfit_defer line
    import test_helm295_layer_budget as T
    for k in list(__import__("os").environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HELM_MEMFIT_PS_TTL_S", "0")
    events = []
    m = T._load(events)
    box = T._Box({T.EMB1: [(T.A, 9 * GB, 8192)]})
    kw = dict(base_url=T.EMB1, backend="embed", fetch=box.fetch, post=lambda u, b: True,
              sleep=lambda s: None, meminfo=lambda: box.mem, memstat=dict(T.STAT), show_post=lambda u, b: {})
    ok, body, cold = m["_memfit_admit"](T.C, "p5-app", 5, hold_ok=True, yield_to=lambda layer: True, **kw)
    assert (ok, cold, body["reason"]) == (False, False, "yield_to_held")
    assert m["_MEMFIT_STATE"]["pending"] == {} and m["_MEMFIT_STATE"]["deferrals_total"] == 0
    assert not [e for e in events if e["event"] in ("memfit_defer", "memfit_admit")]
    ok, body, cold = m["_memfit_admit"](T.C, "p5-app", 5, hold_ok=True, yield_to=lambda layer: False, **kw)
    assert (ok, cold) == (True, True)


# ----------------------------------------------- dispatch: slots released while held ----

class _CountWR(H._WR):
    def __init__(self):
        super().__init__(True)
        self.admits = 0

    def admit(self, model, priority, timeout=None, **kw):
        self.admits += 1
        return True


def _dispatch_ns(monkeypatch):
    n = H._load(monkeypatch)
    _hold_ns(n)
    th = {"acq": 0, "rel": 0}

    def _acq(*a, **kw):
        th["acq"] += 1
        return object(), None

    def _rel(tok):
        th["rel"] += 1
    n.update({"_thermal_slot_acquire": _acq, "_thermal_slot_release": _rel, "_th": th,
              "_WAITING_ROOM": _CountWR(), "_memfit_note_use": lambda *a: None,
              "_memfit_pending_drop": lambda *a, **kw: None, "_lounge_hold_thread_alive": lambda: True,
              "_tier_timeout_s": lambda spec, model: 900,
              "datetime": __import__("datetime").datetime, "timezone": __import__("datetime").timezone})
    return n


DEFER = {"error": "HELM_MEMFIT_DEFER", "reason": "no_fit", "gates": ["no_fit"], "retry_after_ms": 30000,
         "blocking": [], "_defer_detail": {"evictable": [], "pending_bytes": 0}}


def test_held_passenger_holds_no_slots_and_contig_nonblocking(monkeypatch):
    n = _dispatch_ns(monkeypatch)
    calls = []

    def _memfit(model, agent, prio, **kw):
        calls.append(kw)
        return (False, dict(DEFER), False) if len(calls) == 1 else (True, None, False)
    n["_memfit_admit"] = _memfit
    out = {}
    payload = _payload()
    t = threading.Thread(target=lambda: out.update(r=n["dispatch"](dict(H.LOCAL), payload,
                                                                  _monitor_ctx={"agent_id": "p5-app"})))
    t.start()
    while not n["_LOUNGE_HELD"]:
        time.sleep(0.01)
    entry = next(iter(n["_LOUNGE_HELD"].values()))
    assert n["_th"]["acq"] == n["_th"]["rel"] == 1                         # thermal slot released (I3)
    assert n["_WAITING_ROOM"].admits == n["_WAITING_ROOM"].released == 1    # WR slot released (I3)
    entry["event"].set()                                                   # the hold pass releases it
    t.join(5)
    assert out["r"][0] == 200 and n["_calls"] == ["ollama"]
    assert calls[0]["hold_ok"] is True and calls[0]["quiet"] is False and calls[1]["quiet"] is True
    assert n["_th"]["acq"] == n["_th"]["rel"] == 2 and n["_WAITING_ROOM"].released == 2
    assert [e["event"] for e in n["_events"] if e["event"].startswith("lounge_hold")] == ["lounge_hold", "lounge_hold_end"]
    assert payload["_hold_ms"] >= 0 and payload["_hold_reason"] == "no_fit"
    # contig, called non-blocking for a hold-eligible passenger: a busy loader and a previous
    # load still landing both answer loader_busy AT ONCE (C-5; today: up to 180 s + 120 s with slots held)
    import test_helm266_contig_gate as C
    events = []
    g = C._load(events)
    g["_conf"]["HELM_CONTIG_LOCK_WAIT_S"] = "30"
    fleet, kern, clk = C._Ollamas(**{"127.0.0.1:11535": {}, "127.0.0.1:11434": {}}), C._Kernel(C._bi(o9=64)), C._Clock()
    assert g["_CONTIG_LOADER"].acquire(blocking=False)
    try:
        t0 = time.monotonic()
        ok, body, cold = g["_contig_gate_admit"](C.E2B, "p5-app", 5, base_url=C.TINY, fetch=fleet.fetch,
                                                 read=kern.read, run=kern.run, sleep=clk.sleep, clock=clk,
                                                 nonblocking=True)
        assert time.monotonic() - t0 < 1.0
    finally:
        g["_CONTIG_LOADER"].release()
    assert (ok, body["reason"]) == (False, "loader_busy")
    g["_CONTIG_STATE"]["inflight"] = {"instance": "main", "base_url": None, "model": C.HEAVY,
                                      "model_key": C.HEAVY.lower(), "admitted_mono": clk(), "supply_mb": 0}
    ok, body, cold = g["_contig_gate_admit"](C.E2B, "p5-app", 5, base_url=C.TINY, fetch=fleet.fetch,
                                             read=kern.read, run=kern.run, sleep=clk.sleep, clock=clk,
                                             nonblocking=True)
    assert (ok, body["reason"], clk.sleeps) == (False, "loader_busy", [])
    assert g["_CONTIG_LOADER"].acquire(blocking=False)                     # released on that path too
    g["_CONTIG_LOADER"].release()


def test_hold_only_on_last_local_tier(monkeypatch):
    n = _dispatch_ns(monkeypatch)
    seen = []

    def _disp(spec, payload, _monitor_ctx=None):
        seen.append((spec["key"], payload.get("_helm_hold_ok")))
        return 503, dict(DEFER)
    n["dispatch"] = _disp
    a = {"key": "LOCAL_A", "provider": "ollama", "model": "m-a"}
    b = {"key": "LOCAL_B", "provider": "ollama", "model": "m-b"}
    n["_dispatch_with_fallback"]([("LOCAL_A", a), ("LOCAL_B", b), ("CLOUD_FREE", H.FREE)],
                                 _payload(), "t", "p5-app")
    assert seen == [("LOCAL_A", False), ("LOCAL_B", True), ("CLOUD_FREE", False)]


# ------------------------------------------------------------------- hold endings ----

def test_default_deadline_hold_ends_503_at_implicit_max():
    ns = _hold_ns(conf={"HELM_LOUNGE_HOLD_IMPLICIT_MAX_S": "0.3"})
    ns["_lounge_hold_thread_alive"] = lambda: True
    payload = _payload()
    e = ns["_lounge_hold_entry"](payload, "memfit", dict(DEFER), "qwen:35b", None, None, "p5-app", 5, None, None)
    status, body = ns["_lounge_hold_wait"](payload, e, poll_s=0.02)
    assert status == 503 and body["error"] == "HELM_MEMFIT_DEFER"          # TODAY's body (C-3)
    assert body["left_reason"] == "hold_implicit_max" and body["held_ms"] >= 300
    assert body["_meta"]["headers"]["Retry-After"] == "30" and "_defer_detail" not in body
    assert ns["_LOUNGE_HELD"] == {} and ns["_LOUNGE_HOLD_STATE"]["outcomes"] == {"implicit_max": 1}


def test_explicit_deadline_hold_ends_504_with_defer_fields():
    ns = _hold_ns()
    ns["_lounge_hold_thread_alive"] = lambda: True
    payload = _payload(explicit_s=0.25)
    body_in = {**DEFER, "blocking": [{"model": "x", "reason": "inflight"}]}
    e = ns["_lounge_hold_entry"](payload, "memfit", body_in, "qwen:35b", None, None, "p5-app", 5, None, None)
    status, body = ns["_lounge_hold_wait"](payload, e, poll_s=0.02)
    assert (status, body["error"], body["where"], body["hold_reason"]) == (504, "HELM_DEADLINE", "held", "no_fit")
    assert body["gates"] == ["no_fit"] and body["blocking"] == [{"model": "x", "reason": "inflight"}]
    assert body["attainable"] is True and body["deadline_source"] == "header"
    assert ns["_LOUNGE_HELD"] == {}


def test_same_model_holds_share_one_cold_load():
    ns = _hold_ns()
    a, b = _entry(ns, 2, 1, model="big"), _entry(ns, 3, 2, model="big")
    assert ns["_lounge_hold_pass"]([b, a], _mem_decide(200, {"big": 30}), strict=False) == [a["ticket"]]
    assert not b["event"].is_set()                                          # one cold load per model per pass
    assert ns["_lounge_hold_pass"]([b], _mem_decide(200, {"big": 30}, resident={"big"}), strict=False) \
        == [b["ticket"]]                                                    # it landed: b passes as resident


def test_unattainable_hold_raises_alarm_after_600s():
    ns = _hold_ns()
    att = ns["_lounge_attainable"]
    assert att({"action": "defer", "reason": "no_fit", "blocking": [{"model": "e", "reason": "protected"}],
                "evictable": [], "pending_bytes": 0}) is False
    assert att({"action": "defer", "reason": "no_fit", "blocking": [], "evictable": ["m"]}) is True
    assert att({"action": "defer", "reason": "psi_high"}) is True           # transient gate
    now = whole_second_now()   # HELM-494 C6: whole-second base; (now+1)-(now-599) can be 599.999... < 600
    old, young = _entry(ns, 2, 1, ticket="old"), _entry(ns, 2, 2, ticket="young")
    old.update(attainable=False, since=now - 601)
    young.update(attainable=False, since=now - 599)
    ns["_LOUNGE_HELD"].update({"old": old, "young": young})
    fired = []
    assert ns["_lounge_hold_alarms"](now, alarm=lambda t, k: fired.append(k)) == (1, False)
    assert fired == ["helm-lounge-unattainable"]
    assert ns["_lounge_hold_alarms"](now + 1, alarm=lambda t, k: fired.append(k)) == (1, False)   # young now
    assert ns["_lounge_hold_alarms"](now + 2, alarm=lambda t, k: fired.append(k)) == (0, False)   # once each
    assert [e["ticket"] for e in ns["_events"] if e["event"] == "lounge_hold_unattainable"] == ["old", "young"]


def test_dead_hold_thread_passengers_self_check():
    ns = _hold_ns(conf={"HELM_LOUNGE_HOLD_TICK_S": "0.5"})
    ns["_lounge_hold_thread_alive"] = lambda: False
    ns["_lounge_precheck"] = lambda e, reserved: {"action": "fits", "need_bytes": 1}
    payload = _payload()
    e = ns["_lounge_hold_entry"](payload, "memfit", dict(DEFER), "qwen:35b", None, None, "p5-app", 5, None, None)
    t0 = time.monotonic()
    assert ns["_lounge_hold_wait"](payload, e, poll_s=0.05) is None        # released by its own check
    assert time.monotonic() - t0 < 3
    assert ns["_LOUNGE_HOLD_STATE"]["thread_dead_total"] >= 1
    assert [x["event"] for x in ns["_events"]].count("lounge_hold_thread_dead") == 1


def test_strict_flag_blocks_lower_loader():
    ns = _hold_ns()
    need = {"huge": 100, "small": 10}
    for strict, expect in ((False, ["small"]), (True, [])):
        hi, lo = _entry(ns, 2, 1, model="huge"), _entry(ns, 5, 2, model="small")
        rel = ns["_lounge_hold_pass"]([hi, lo], _mem_decide(40, need), strict=strict)
        assert [e["model"] for e in (hi, lo) if e["ticket"] in rel] == expect


def test_memory_caller_never_enters_hold():
    ns = _hold_ns()
    assert ns["_lounge_hold_eligible"](_payload(agent="p5-app"), "p5-app") is True
    assert ns["_lounge_hold_eligible"](_payload(agent="example-memory"), "example-memory") is False
    assert ns["_lounge_hold_eligible"](_payload(hold_ok=False), "p5-app") is False      # not the last tier
    # source pins: memory callers bypass memfit/contig before any decision (I4)
    src = _SRC.read_text()
    for fn in ("_memfit_admit", "_contig_gate_admit"):
        body = ast.get_source_segment(src, next(n for n in _TREE.body if isinstance(n, ast.FunctionDef) and n.name == fn))
        first = body.index("_is_memory_critical_caller(agent_id)")
        assert first < body.index("_memfit_decide(" if fn == "_memfit_admit" else "_CONTIG_LOADER.acquire")
        # HELM-293: _memfit_admit now keeps memory callers exempt except the swap_low wait of a large cold
        # load; embedders and every resident model still bypass before any decision.
        window = 200 if fn == "_memfit_admit" else 120
        assert "return True, None, False" in body[first:first + window]


# ------------------------------------------------------ randomized slot-leak test ----

def test_random_runs_leak_no_slots(monkeypatch):
    n = _dispatch_ns(monkeypatch)
    n.update({"itertools": itertools, "_THERMAL_STATE_LOCK": threading.Lock(), "_THERMAL": {"gate_errors": 0},
              "_thermal_wake_sampler": lambda reason=None: None})
    _exec_into(n, funcs=("_thermal_slot_acquire",), classes=("ThermalGate", "WaitingRoom"))
    gate, room = n["ThermalGate"](), n["WaitingRoom"](cap=1)
    gate.configure("GREEN", 2, None, 5, 50.0)
    n["_THERMAL_GATE"], n["_WAITING_ROOM"] = gate, room
    n["_thermal_slot_release"] = lambda tok: gate.release(tok)
    rng = random.Random(20261030)
    holds = {"n": 0}

    def _check_empty():
        g, r = gate.snapshot(), room.snapshot()
        assert (g["inflight"], g["queued"], r["inflight"], r["waiting"]) == (0, 0, {}, 0), (g, r)

    def _fake_wait(payload, entry):
        _check_empty()                                    # I3: nothing held while waiting
        holds["n"] += 1
        return rng.choice([None, None, (503, {"error": "HELM_MEMFIT_DEFER"}), (504, {"error": "HELM_DEADLINE"}),
                           (499, {"error": "CLIENT_GONE"})])
    n["_lounge_hold_wait"] = _fake_wait
    n["_memfit_admit"] = lambda *a, **kw: rng.choice([(True, None, False), (True, None, True),
                                                       (False, dict(DEFER), False)])
    n["_contig_gate_admit"] = lambda *a, **kw: rng.choice(
        [(True, None, False), (True, None, True), (False, {"error": "HELM_CONTIG_DEFER", "reason": "loader_busy",
                                                           "retry_after_ms": 1000}, False),
         (False, {"error": "HELM_CONTIG_DEFER", "reason": "contig_short", "retry_after_ms": 1000}, False)])
    n["_contig_load_done"] = lambda *a, **kw: None

    def _call(*a, **kw):
        r = rng.random()
        if r < 0.15:
            raise RuntimeError("socket reset")
        return (200, {"ok": True}) if r < 0.8 else (502, {"error": "x", "error_id": "HELM-OLLAMA-CALL-TIMEOUT"})
    n["_call_ollama"] = _call
    t0 = time.monotonic()
    outcomes = set()
    for _ in range(1000):
        pre = rng.random()
        blocker = None
        past = time.monotonic() - 1.0
        payload = _payload(hold_ok=rng.random() < 0.7)
        if pre < 0.1:                                     # gate full: the passenger's deadline expires there
            blocker = [gate.acquire(2)[0], gate.acquire(2)[0]]
            payload["_helm_deadline"] = (past, "header", True, 1.0)
        elif pre < 0.2:                                   # WR full: expires in the WaitingRoom
            assert room.admit("gemma-local", 2) is True
            blocker = "wr"
            payload["_helm_deadline"] = (past, "header", True, 1.0)
        try:
            status = n["dispatch"](dict(H.LOCAL), payload, _monitor_ctx={"agent_id": "p5-app"})[0]
        except RuntimeError:
            status = "raised"
        outcomes.add(status)
        if blocker == "wr":
            room.release("gemma-local")
        elif blocker:
            for tok in blocker:
                gate.release(tok)
        _check_empty()
    assert time.monotonic() - t0 <= 20
    assert holds["n"] > 50 and {200, 503, 504, "raised"} <= outcomes


# ------------------------------------------------ R-8: boarding exit drops the pending reservation ----

def test_boarding_deadline_exit_drops_memfit_pending():
    """review R-8: memfit admitted a cold load (pending reservation keyed (instance, model)), contig
    admitted, then < 1 s of the explicit deadline is left -> the 504 must drop the reservation first,
    or other cold loads on the layer defer against a phantom for PENDING_TTL_S. Source pin."""
    src = _SRC.read_text()
    body = ast.get_source_segment(src, next(n for n in _TREE.body
                                            if isinstance(n, ast.FunctionDef) and n.name == "dispatch"))
    i = body.index("if _dl_rem < 1.0:")
    seg = body[i:body.index("return 504", i)]
    assert 'payload.get("_memfit_cold")' in seg
    assert '_memfit_pending_drop' in seg and "base_url=_tier_base" in seg
