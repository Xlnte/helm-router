"""ST-004 delivery 2: `memory_roster:` reader + WaitingRoom lane aging.

 (brief §5.2, §7, §8;
review F-02, F-05, L-02).

SAFETY (harness pattern of test_helm_thermal_pressure.py): the proxy module is
NEVER imported. The WaitingRoom class and the roster/aging helpers are extracted
from the source with `ast` and exec'd in an isolated namespace — no port bind, no
network, no config reads. Aging math is tested with an injected clock, so no test
sleeps for 45 s.

Run:  python3 -m pytest /srv/helm/tests/test_st004_d2_roster_aging.py -q
"""
import ast
import collections
import itertools
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parent.parent
_SRC = Path(os.environ.get("HELM_WR_SRC") or _REPO / "helm-proxy-v2.py")
_OVERLAY = _REPO / "telemetry" / "helm_priorities_overlay.yaml.example"
sys.path.insert(0, str(_REPO))
from lib import config_paths as _config_paths  # noqa: E402
# INFRA-464: live file resolves /srv/helm/config first, <old-home> for one release.
_LIVE_PRIORITIES = Path(_config_paths.resolve("HELM_PRIORITIES", "helm-priorities.yaml"))

_WANTED_FUNCS = {
    "_prio_num", "_roster_match", "_conf_float", "_conf_float_loud",
    "_memory_roster_source", "_memory_roster_reason", "_thermal_memory_roster", "_memory_roster_degraded",
    "_conf_bad_value",
    "_memory_roster_effective", "_memory_roster_fallback", "_conf_csv", "_memory_roster_status", "_is_memory_critical_caller",
    "_lane_aging_floor",
    "_wr_wait_reset", "_wr_wait_record", "_wr_wait_fields",
}
_WANTED_CLASSES = {"WaitingRoom"}
_WANTED_CONSTS = {
    "_THERMAL_ROSTER_EXCLUDE", "_MEMORY_ROSTER_MIN", "_MEMORY_ROSTER_MAX", "_MEMORY_ROSTER_KEY",
    "_MEMORY_ROSTER_FALLBACK", "_MEMORY_ROSTER_FAULT_LOCK", "_MEMORY_ROSTER_FAULT",
    "_MEMORY_ROSTER_LOG_INTERVAL_S", "_MEMORY_ROSTER_FIX", "_LANE_AGING_STEP_DEFAULT", "_LANE_AGING_FLOOR",
    "_WR_PAYLOAD_KEYS", "_WR_WAIT_RECORD_FAULT_LOGGED", "_LANE_AGING_FAULT_LOGGED",
    "_CONF_BAD_VALUE_LOCK", "_CONF_BAD_VALUE_FAULT", "_CONF_BAD_VALUE_LOG_INTERVAL_S",
}

ROSTER = ["example-memory", "example-memory-search", "example-memory-augment", "example-memory-index", "example-memory-chain", "example-memory-bridge"]


def _tree():
    return ast.parse(_SRC.read_text())


def _load_namespace(priorities=None):
    keep = []
    for node in _tree().body:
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
    events = []
    ns = {"__name__": "helm_st004_d2_test_ns", "time": time, "threading": threading,
          "itertools": itertools, "_collections": collections, "json": json, "os": os,
          "log_line": lambda ev: events.append(dict(ev)),
          "_conf": {},
          "_priorities": ({"never_cloud": ROSTER + ["embed"], "memory_roster": list(ROSTER)}
                          if priorities is None else priorities)}
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent (test_helm73)
    ns["_events"] = events
    ns["_WAITING_ROOM"] = ns["WaitingRoom"](cap=4, admit_timeout=180.0)
    return ns


@pytest.fixture
def ns(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    return _load_namespace()


def _ev(ns, name):
    return [e for e in ns["_events"] if e.get("event") == name]


# ==========================================================================
# 1. memory_roster reader (brief §5.2, review F-02)
# ==========================================================================

def test_roster_present_is_read_from_memory_roster_not_never_cloud(ns):
    """After the census apply never_cloud carries ~33 flags; the roster must NOT widen."""
    ns["_priorities"] = {"never_cloud": ROSTER + ["embed", "example-grader", "example_dispatcher", "helm_bench",
                                                    "example-brief", "example-ui", "saga", "example-research"],
                         "memory_roster": list(ROSTER)}
    roster = ns["_thermal_memory_roster"]()
    assert sorted(roster) == sorted(ROSTER)
    for aid in ("example-grader-embed", "example_dispatcher", "helm_bench", "example-brief", "example-ui"):
        assert ns["_is_memory_critical_caller"](aid) is False, aid
    assert ns["_is_memory_critical_caller"]("example-memory-core-embed") is True
    assert ns["_memory_roster_degraded"]() is False
    st = ns["_memory_roster_status"]()
    assert st["memory_roster_degraded"] is False and st["memory_roster_source"] == "memory_roster"
    assert st["exempt_roster_size"] == 6
    assert not _ev(ns, "helm_memory_roster_degraded")


def test_roster_absent_takes_the_degraded_path_loudly_never_silently_empty(ns):
    """Pre-ST-004 file (no memory_roster key): the never_cloud derivation is used
    AND the state is degraded — logged with a reason, counted, published."""
    ns["_priorities"] = {"never_cloud": ROSTER + ["embed"]}
    roster = ns["_thermal_memory_roster"]()
    assert sorted(roster) == sorted(ROSTER)          # never empty
    assert ns["_memory_roster_degraded"]() is True
    assert ns["_is_memory_critical_caller"]("example-memory") is True   # memory never silenced
    assert ns["_is_memory_critical_caller"]("example-cabinet") is False
    deg = _ev(ns, "helm_memory_roster_degraded")
    assert deg and deg[0]["reason"] == "key_absent" and deg[0]["source"] == "never_cloud"
    assert deg[0]["roster_size"] == 6
    st = ns["_memory_roster_status"]()
    assert st["memory_roster_degraded"] is True and st["memory_roster_source"] == "never_cloud"
    assert st["memory_roster_degraded_hits"] >= 1


def test_roster_absent_and_never_cloud_empty_is_still_not_empty(ns):
    """Both keys missing: built-in fallback in force, never [] as the only signal."""
    ns["_priorities"] = {}
    assert ns["_thermal_memory_roster"]() == []
    assert ns["_memory_roster_degraded"]() is True
    assert ns["_memory_roster_effective"]() == list(ns["_MEMORY_ROSTER_FALLBACK"])
    assert ns["_is_memory_critical_caller"]("example-memory-search-embed") is True


@pytest.mark.parametrize("roster", [[], ["example-memory"], ["example-memory", "example-memory-search"]])
def test_roster_present_but_under_strength_is_degraded(ns, roster):
    ns["_priorities"] = {"never_cloud": ROSTER, "memory_roster": list(roster)}
    assert ns["_memory_roster_degraded"]() is True
    deg = _ev(ns, "helm_memory_roster_degraded")
    assert deg and deg[0]["reason"] == "under_strength" and deg[0]["roster_size"] == len(roster)
    assert ns["_is_memory_critical_caller"]("example-memory-augment") is True      # built-in fallback in force
    assert ns["_is_memory_critical_caller"]("example-grader") is False


def test_roster_over_strength_is_degraded_never_widened(ns):
    """PR #3 review FN-1: a hand-edited 40-token memory_roster (never_cloud pasted under
    the key) must NOT widen the roster — degraded, reason over_strength, built-in six."""
    wide = ROSTER + ["example-grader", "example_dispatcher", "helm_bench", "example-brief", "example-ui", "saga", "example-research",
                     "example-messenger", "example-stt-svc", "telegram-mcp", "example-items-factory", "cabinet-tools"]
    wide += ["app%02d" % i for i in range(40 - len(wide))]
    assert len(wide) == 40
    ns["_priorities"] = {"never_cloud": list(wide), "memory_roster": list(wide)}
    assert ns["_memory_roster_degraded"]() is True
    deg = _ev(ns, "helm_memory_roster_degraded")
    assert deg and deg[0]["reason"] == "over_strength" and deg[0]["roster_size"] == 40
    assert deg[0]["roster_max"] == 8 and "trim" in deg[0]["fix"]
    for aid in ("example-grader-embed", "example_dispatcher", "helm_bench", "example-brief", "example-ui"):
        assert ns["_is_memory_critical_caller"](aid) is False, aid
    assert ns["_is_memory_critical_caller"]("example-memory") is True
    assert ns["_memory_roster_effective"]() == list(ns["_MEMORY_ROSTER_FALLBACK"])
    st = ns["_memory_roster_status"]()
    assert st["memory_roster_degraded"] is True and st["memory_roster_reason"] == "over_strength"
    assert st["memory_roster_degraded_hits"] >= 1


@pytest.mark.parametrize("n,reason", [(2, "under_strength"), (3, None), (8, None), (9, "over_strength")])
def test_roster_bounds_are_inclusive_three_to_eight(ns, n, reason):
    toks = ["mem%d" % i for i in range(n)]
    ns["_priorities"] = {"never_cloud": toks, "memory_roster": toks}
    assert ns["_memory_roster_reason"](ns["_thermal_memory_roster"](), "memory_roster") == reason
    assert ns["_memory_roster_degraded"]() is (reason is not None)
    assert ns["_memory_roster_status"]()["memory_roster_reason"] == reason


def test_roster_reason_key_absent_wins_over_size(ns):
    assert ns["_memory_roster_reason"](ROSTER, "never_cloud") == "key_absent"
    assert ns["_memory_roster_reason"]([], "never_cloud") == "key_absent"
    assert ns["_memory_roster_reason"](ROSTER, "memory_roster") is None


def test_roster_present_but_not_a_list_is_absent(ns):
    ns["_priorities"] = {"never_cloud": ROSTER, "memory_roster": "example-memory"}
    assert ns["_memory_roster_source"]()[0] == "never_cloud"
    assert ns["_memory_roster_degraded"]() is True


def test_roster_excludes_bare_embed_and_normalises_case(ns):
    ns["_priorities"] = {"never_cloud": [], "memory_roster": [" Example-Memory ", "embed", "Example-Memory-Search", "", "example-memory-augment"]}
    assert ns["_thermal_memory_roster"]() == ["example-memory", "example-memory-search", "example-memory-augment"]


def test_roster_bounds_constants_match_the_sync(ns):
    assert ns["_MEMORY_ROSTER_MIN"] == 3 and ns["_MEMORY_ROSTER_MAX"] == 8
    assert ns["_MEMORY_ROSTER_KEY"] == "memory_roster"


def test_repo_overlay_roster_is_within_bounds_and_excludes_non_memory_callers():
    """The overlay is the roster's source of truth today (brief §5.2)."""
    doc = yaml.safe_load(_OVERLAY.read_text())
    roster = doc["memory_roster"]
    assert 3 <= len(roster) <= 8
    assert sorted(roster) == sorted(list(ROSTER) + ["example-memory-v2"])   # HELM-275 (v3.2): Example-Memory-V2 importers joined the roster
    for bad in ("example-grader", "example_dispatcher", "helm_bench", "embed"):
        assert bad not in roster
    assert doc["aliases"]["example-memory-index"] == 2                    # HELM-144
    assert "example-memory-index" in doc["extra_never_cloud"]             # roster tokens stay never_cloud


def test_live_shaped_priorities_file_keeps_the_roster_within_bounds(ns):
    """Reads the REAL generated file when readable (brief §5.2 test). Holds before
    the apply (never_cloud derivation, 6) and after (memory_roster key)."""
    if not (_LIVE_PRIORITIES.exists() and os.access(_LIVE_PRIORITIES, os.R_OK)):
        pytest.skip(f"{_LIVE_PRIORITIES} not readable here")
    ns["_priorities"] = yaml.safe_load(_LIVE_PRIORITIES.read_text()) or {}
    roster = ns["_thermal_memory_roster"]()
    assert ns["_MEMORY_ROSTER_MIN"] <= len(roster) <= ns["_MEMORY_ROSTER_MAX"], roster
    for bad in ("example-grader", "example_dispatcher", "helm_bench", "embed"):
        assert bad not in roster, roster


# ==========================================================================
# 2. Aging math (brief §7) — injected clock, no sleeping
# ==========================================================================

class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _room(ns, step, cap=1):
    room = ns["WaitingRoom"](cap=cap, admit_timeout=180.0, aging_step_s=step)
    return room


def _entry(room, pnum, t0, floor, seq=0, model="m"):
    return [pnum, seq, model, t0, floor]


def test_effective_priority_steps_one_level_per_step_floor_p2(ns):
    room = _room(ns, step=45.0)
    e = _entry(room, 5, t0=1000.0, floor=2)
    assert room._effective(e, 1000.0) == 5           # 0 s
    assert room._effective(e, 1044.9) == 5           # < one step
    assert room._effective(e, 1045.0) == 4           # 45 s
    assert room._effective(e, 1090.0) == 3           # 90 s
    assert room._effective(e, 1135.0) == 2           # 135 s: reaches the P2 class
    assert room._effective(e, 1999.0) == 2           # floor, never above P2


def test_step_zero_is_off(ns):
    room = _room(ns, step=0.0)
    e = _entry(room, 5, t0=1000.0, floor=2)
    assert room._effective(e, 9999.0) == 5


def test_non_roster_waiter_never_ages(ns):
    room = _room(ns, step=45.0)
    e = _entry(room, 5, t0=1000.0, floor=None)
    assert room._effective(e, 9999.0) == 5


def test_p1_and_p2_roster_waiters_are_untouched_by_the_floor(ns):
    """max(floor, p - k) must never DEMOTE a P1 to P2."""
    room = _room(ns, step=45.0)
    assert room._effective(_entry(room, 1, 1000.0, 2), 9999.0) == 1
    assert room._effective(_entry(room, 2, 1000.0, 2), 9999.0) == 2


def test_aged_waiter_is_ordered_ahead_of_a_later_p3_and_behind_an_earlier_p2(ns):
    """Ordering = (effective priority, arrival). F-03: an aged waiter beats LATER
    arrivals at the same level; an EARLIER P2 still wins."""
    room = _room(ns, step=45.0)
    aged = [5, 10, "m", 1000.0, 2]      # P5 roster caller, enqueued at t=1000
    later_p3 = [3, 11, "m", 1100.0, None]
    earlier_p2 = [2, 9, "m", 1100.0, None]
    room._waiters = [aged, later_p3]
    assert room._is_best("m", aged, 1100.0) is True      # 100 s waited -> P3, seq 10 < 11
    assert room._is_best("m", later_p3, 1100.0) is False
    room._waiters = [aged, later_p3, earlier_p2]
    assert room._is_best("m", aged, 1200.0) is False     # P2 floor ties on level, seq 9 wins
    assert room._is_best("m", earlier_p2, 1200.0) is True


def test_admit_reports_aged_levels_on_the_ctx_and_snapshot_counts_aged_waiters(ns):
    """Real admit(): cap 1 held by another thread; the P5 roster waiter ages under an
    injected clock and is admitted with wr_aged_levels=3 once the slot frees."""
    clock = _Clock(1000.0)
    ns["time"] = type("T", (), {"monotonic": staticmethod(clock), "sleep": time.sleep})
    room = _room(ns, step=45.0, cap=1)
    room.admit("m", 2)                               # slot taken, no wait
    ctx = {}
    done = threading.Event()
    result = {}

    def waiter():
        result["clean"] = room.admit("m", 5, aging_floor=2, wr_ctx=ctx)
        done.set()

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    deadline = time.time() + 5
    while room.snapshot()["waiting"] < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert room.snapshot()["waiting"] == 1 and room.snapshot()["aged_waiters"] == 0
    clock.t = 1135.0                                 # 135 s later, still waiting
    with room._cv:
        room._cv.notify_all()
    time.sleep(0.05)
    snap = room.snapshot()
    assert snap["aged_waiters"] == 1 and snap["aging_step_s"] == 45.0
    room.release("m")
    assert done.wait(5) and result["clean"] is True
    assert ctx["_wr_aged_levels"] == 3
    assert room.snapshot()["aged_admitted_total"] == 1
    fields = ns["_wr_wait_fields"]({**ctx, "_wr_admit": "clean", "_wr_wait_ms": 1})
    assert fields["wr_aged_levels"] == 3


def test_admit_without_aging_kwargs_is_unchanged_and_emits_no_aged_key(ns):
    room = _room(ns, step=45.0, cap=4)
    ctx = {}
    assert room.admit("m", "P5", wr_ctx=ctx) is True
    assert ctx["_wr_aged_levels"] == 0
    assert "wr_aged_levels" not in ns["_wr_wait_fields"]({**ctx, "_wr_admit": "clean", "_wr_wait_ms": 0})
    assert room.snapshot()["aged_admitted_total"] == 0
    assert room.admit("m", 3) is True                # positional call shape of every fake


def test_invalid_floor_is_ignored_not_raised(ns):
    room = _room(ns, step=45.0, cap=4)
    for bad in ("x", 0, 9, None, True):
        assert room.admit("m", 5, aging_floor=bad) is True
        room.release("m")
    assert room.snapshot()["aged_admitted_total"] == 0


def test_set_aging_step_clamps_and_wakes(ns):
    room = _room(ns, step=45.0)
    room.set_aging_step(-5)
    assert room.aging_step_s == 0.0
    room.set_aging_step("30")
    assert room.aging_step_s == 30.0
    room.set_aging_step("bad")                       # unchanged, never raises
    assert room.aging_step_s == 30.0


# ==========================================================================
# 3. Floor resolution + conf (brief §7, review F-05)
# ==========================================================================

def test_lane_aging_floor_is_p2_for_roster_callers_only(ns):
    ns["_WAITING_ROOM"].set_aging_step(45.0)
    assert ns["_lane_aging_floor"]("example-memory-core-semantic") == 2
    assert ns["_lane_aging_floor"]("example-memory-index-canon") == 2
    assert ns["_lane_aging_floor"]("crm-example-dispatcher:x") is None
    assert ns["_lane_aging_floor"]("example-intake-worker") is None
    assert ns["_lane_aging_floor"]("embed") is None
    assert ns["_lane_aging_floor"](None) is None


def test_lane_aging_floor_is_p2_on_the_key_absent_window(ns):
    """Review Q5: between the HELM restart and the census apply the file has no
    memory_roster; the built-in fallback must still drive aging for the six."""
    ns["_priorities"] = {"never_cloud": ROSTER}
    ns["_WAITING_ROOM"].set_aging_step(45.0)
    assert ns["_lane_aging_floor"]("example-memory") == 2
    assert ns["_lane_aging_floor"]("example-grader-embed") is None


def test_lane_aging_floor_is_none_when_aging_is_off(ns):
    ns["_WAITING_ROOM"].set_aging_step(0)
    assert ns["_lane_aging_floor"]("example-memory") is None


def test_lane_aging_floor_never_raises(ns):
    ns["_is_memory_critical_caller"] = lambda aid: (_ for _ in ()).throw(RuntimeError("boom"))
    ns["_WAITING_ROOM"].set_aging_step(45.0)
    assert ns["_lane_aging_floor"]("example-memory") is None
    ev = _ev(ns, "lane_aging_floor_fault")
    assert ev and ev[0]["error_id"] == "HELM-LANE-AGING-FLOOR" and ev[0]["exception_class"] == "RuntimeError"
    assert ns["_lane_aging_floor"]("example-memory") is None
    assert len(_ev(ns, "lane_aging_floor_fault")) == 1          # logged once


def test_conf_float_loud_applies_default_and_logs_bad_value(ns):
    ns["_conf"] = {"HELM_LANE_AGING_STEP_S": "forty"}
    assert ns["_conf_float_loud"]("HELM_LANE_AGING_STEP_S", 45.0) == 45.0
    ev = _ev(ns, "helm_conf_bad_value")
    assert ev and ev[0]["error_id"] == "HELM-CONF-BAD-VALUE" and ev[0]["key"] == "HELM_LANE_AGING_STEP_S"
    assert ev[0]["value_snip"] == "forty" and ev[0]["applied"] == 45.0
    ns["_events"].clear()
    ns["_conf"] = {"HELM_LANE_AGING_STEP_S": "0"}
    assert ns["_conf_float_loud"]("HELM_LANE_AGING_STEP_S", 45.0) == 0.0
    ns["_conf"] = {}
    assert ns["_conf_float_loud"]("HELM_LANE_AGING_STEP_S", 45.0) == 45.0
    assert not _ev(ns, "helm_conf_bad_value")                    # missing is not malformed
    ns["_conf"] = {"HELM_LANE_AGING_STEP_S": "-3"}
    assert ns["_conf_float_loud"]("HELM_LANE_AGING_STEP_S", 45.0) == 45.0
    assert _ev(ns, "helm_conf_bad_value")[-1]["value_snip"] == "-3"   # negative is malformed


def test_conf_float_is_the_loud_reader_now(ns):
    """PR #3 review FN-3 (F-05 class, second occurrence): WR_SPILL_THRESHOLD_S and
    CLOUD_ESCAPE_APPROVAL_WINDOW_S go through _conf_float, which must not swallow."""
    ns["_conf"] = {"WR_SPILL_THRESHOLD_S": "abc", "CLOUD_ESCAPE_APPROVAL_WINDOW_S": "-60"}
    assert ns["_conf_float"]("WR_SPILL_THRESHOLD_S", 180.0) == 180.0
    assert ns["_conf_float"]("CLOUD_ESCAPE_APPROVAL_WINDOW_S", 60.0) == 60.0
    ev = _ev(ns, "helm_conf_bad_value")
    assert [e["key"] for e in ev] == ["WR_SPILL_THRESHOLD_S", "CLOUD_ESCAPE_APPROVAL_WINDOW_S"]
    assert all(e["error_id"] == "HELM-CONF-BAD-VALUE" for e in ev)
    assert ns["_conf_float"]("WR_SPILL_THRESHOLD_S", 180.0) == 180.0     # same bad value again
    assert len(_ev(ns, "helm_conf_bad_value")) == 2                       # throttled per (key, value)
    assert ns["_CONF_BAD_VALUE_FAULT"]["hits"] == 3                        # every hit counted
    ns["_conf"] = {"WR_SPILL_THRESHOLD_S": "180"}
    assert ns["_conf_float"]("WR_SPILL_THRESHOLD_S", 1.0) == 180.0
    assert len(_ev(ns, "helm_conf_bad_value")) == 2


def test_conf_bad_value_relogs_after_the_interval(ns):
    ns["_CONF_BAD_VALUE_LOG_INTERVAL_S"] = 0.0
    for _ in range(3):
        ns["_conf_bad_value"]("K", "bad", 1.0, ValueError("x"))
    assert len(_ev(ns, "helm_conf_bad_value")) == 3
    assert _ev(ns, "helm_conf_bad_value")[-1]["hits"] == 3


def test_defaults(ns):
    assert ns["_LANE_AGING_STEP_DEFAULT"] == 45.0 and ns["_LANE_AGING_FLOOR"] == 2


# ==========================================================================
# 4. F-05 invariant: the aged level never leaves the WaitingRoom
# ==========================================================================

def test_wr_payload_keys_cover_the_aged_level_and_reset_pops_it(ns):
    # HELM-240 added the log-only _options_applied key to the same tuple (v2.20);
    # HELM-248 the log-only _ollama_timeout_s (v2.22).
    assert set(ns["_WR_PAYLOAD_KEYS"]) == {"_wr_wait_ms", "_wr_admit", "_wr_aged_levels",
                                           "_options_applied", "_ollama_timeout_s",
                                           "_gate_wait_ms", "_gate_scope",
                            "_channel", "_channels", "_channel_kind",
                            "_helm_deadline", "_helm_passenger", "_helm_hold_ok",
                            "_hold_ms", "_hold_reason", "_boarded_at"}   # R2 S-2 (HELM-253); R2 O-2 channel keys; R2 O-3 lounge keys
    payload = {"_wr_aged_levels": 3, "_wr_wait_ms": 1, "_wr_admit": "clean", "priority": 5,
               "_options_applied": {"temperature": 0.0, "mapped": ["temperature"]},
               "_ollama_timeout_s": 900}
    ns["_wr_wait_reset"](payload)
    assert payload == {"priority": 5}


def test_aged_admission_leaves_payload_priority_and_wr_fields_shape_intact(ns):
    """An aged admission changes exactly one log field: wr_aged_levels. The payload's
    resolved priority (what the cloud gate and the route event read) is untouched."""
    room = _room(ns, step=45.0, cap=4)
    payload = {"priority": 5, "agent_id": "example-memory-index-canon"}
    ns["_wr_wait_reset"](payload)
    t0 = time.monotonic()
    clean = room.admit("m", payload["priority"], aging_floor=2, wr_ctx=payload)
    ns["_wr_wait_record"](payload, t0, clean)
    assert payload["priority"] == 5
    fields = ns["_wr_wait_fields"](payload)
    assert set(fields) == {"wr_wait_ms", "wr_admit"}             # no aging happened: no key
    payload["_wr_aged_levels"] = 3                                # as an aged admission would set
    fields = ns["_wr_wait_fields"](payload)
    assert set(fields) == {"wr_wait_ms", "wr_admit", "wr_aged_levels"} and fields["wr_aged_levels"] == 3
    assert payload["priority"] == 5


def test_forged_aged_levels_never_surface_without_a_recorded_admission(ns):
    assert "wr_aged_levels" not in ns["_wr_wait_fields"]({"_wr_aged_levels": 7})
    assert "wr_aged_levels" not in ns["_wr_wait_fields"]({"_wr_aged_levels": "3", "_wr_admit": "clean"})


# ==========================================================================
# 5. Wiring (AST only)
# ==========================================================================

def _admit_calls():
    for node in ast.walk(_tree()):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "admit" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "_WAITING_ROOM"):
            yield node


def test_both_admit_sites_pass_a_lane_floor_and_the_wr_ctx():
    sites = list(_admit_calls())
    assert len(sites) == 3   # dispatch(), _handle_embeddings, _hf_run (HELM-175)
    for call in sites:
        kws = {k.arg: k.value for k in call.keywords}
        assert "aging_floor" in kws and "wr_ctx" in kws, ast.dump(call)
        f = kws["aging_floor"]
        assert isinstance(f, ast.Call) and isinstance(f.func, ast.Name) and f.func.id == "_lane_aging_floor"


def test_every_dict_payload_copy_pops_all_wr_payload_keys():
    sites = 0
    for node in ast.walk(_tree()):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for i, stmt in enumerate(body):
            if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == "dict"
                    and stmt.value.args and isinstance(stmt.value.args[0], ast.Name)
                    and stmt.value.args[0].id == "payload"
                    and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "body"):
                continue
            sites += 1
            nxt = body[i + 1]
            assert isinstance(nxt, ast.For) and isinstance(nxt.iter, ast.Name)
            assert nxt.iter.id == "_WR_PAYLOAD_KEYS", f"line {stmt.lineno}"
    assert sites == 2


def test_reload_config_applies_the_aging_step_loudly():
    src = _SRC.read_text()
    assert '_conf_float_loud("HELM_LANE_AGING_STEP_S", _LANE_AGING_STEP_DEFAULT)' in src
    assert "_WAITING_ROOM.set_aging_step(" in src


def test_pressure_state_publishes_aged_waiters():
    fn = next(n for n in _tree().body if isinstance(n, ast.FunctionDef) and n.name == "_pressure_state")
    keys = {c.value for c in ast.walk(fn) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    assert "aged_waiters" in keys
