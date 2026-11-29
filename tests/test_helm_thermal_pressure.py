"""HELM-THERMAL tests: SoC thermal-zone pressure input + WaitingRoom ceiling.




SAFETY (same harness pattern as test_helm73_ollama_monitor.py): the proxy
module is NEVER imported. The thermal functions, the WaitingRoom class and the
HELM-64/65 pressure functions they fold into are extracted from the source with
`ast` and exec'd in an isolated namespace — no port bind, no network, no config
reads, no side effects. sysfs is never read in the unit tests: every zone file
is a tmp_path file, and `_thermal_zone_files` is replaced per test. The ONE
test that touches real /sys/class/thermal is read-only and skipped when the
tree is absent.

Run:  python3 -m pytest /srv/helm/tests/test_helm_thermal_pressure.py -q
Env:  HELM_THERMAL_SRC=/path/to/proxy.py overrides the source searched.
"""
import ast
import collections
import itertools
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from _proxy_paths import add_proxy_paths  # noqa: E402

_SEARCH = [
    os.environ.get("HELM_THERMAL_SRC") or "",
    str(Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"),  # the repo copy
]

_WANTED_FUNCS = {
    # HELM-THERMAL (new)
    "_pressure_thermal_enabled", "_thermal_cap_enabled", "_thermal_thresholds", "_thermal_green_low_limit",
    "_thermal_zone_files", "_read_thermal_zones", "_thermal_raw_state",
    "_thermal_cap_for", "_thermal_update",
    # HELM-THERMAL RED policy (decision 2026-09-05)
    "_thermal_defer_enabled", "_is_memory_critical_caller", "_thermal_defer_decision",
    "_thermal_deferred_body", "_defer_conf",
    "_roster_match", "_thermal_memory_roster", "_is_untagged_memory_embed_model",
    "_memory_roster_source", "_memory_roster_reason", "_lane_aging_floor",  # ST-004 D2
    "_conf_bad_value",  # PR #3 FN-3: _pressure_conf_num/_defer_conf/_isolation_conf log malformed values
    # HELM-114 FIX-NOW: the shared roster helper's under-strength guard
    "_memory_roster_degraded", "_memory_roster_status",
    # HELM-64 P1 / HELM-65 (existing — the machinery the thermal signal folds into)
    "_pressure_conf_num", "_more_severe", "_raw_pressure_state", "_pressure_state",
    "_pressure_headers", "_pressure_enabled", "_pressure_ollama_enabled",
    "_ollama_pressure_state", "_ollama_saturation_snapshot", "_recent_avg_latency_ms",
    "_prio_num",
    # HELM-178 thermal zones v2: box-wide gate, RED dwell, sampler, hold body
    "_thermal_global_enabled", "_thermal_next_state", "_thermal_limits_for",
    "_thermal_retry_after_ms", "_thermal_hold_body", "_thermal_hold_headers",
    "_client_gone_body",  # HELM-217: CLIENT_GONE shape (HELM-195c)
    "_thermal_slot_acquire", "_thermal_slot_release", "_thermal_sampler_interval",
    "_thermal_sampler_loop", "_thermal_metrics",
    # thermal zones v3 (decision 20260926): CPU%/RAM% recording in ORANGE/RED
    "_thermal_sample_event_enabled", "_parse_proc_stat", "_cpu_pct_from_stat",
    "_parse_meminfo", "_thermal_sample_tick", "_thermal_sample_fields",
    # HELM-292 (v2.31): swap / PSI / Shmem / GPU-held telemetry on the same tick
    "_parse_meminfo_ext", "_parse_psi_memory", "_parse_zram_mm_stat", "_memstat_compute",
    "_memstat_read", "_memstat_latest", "_memstat_status",
    "_gpu_pct_record", "_gpu_pct_cached",   # decision 20260926 status-page gpu_pct
    # v2.7 (HELM-182, 20260930): dynamic cadence, dT/dt projection (shadow),
    # volatile history ring, RED incident capture, /thermal-history body.
    "_thermal_predict_enabled", "_thermal_predict_mode", "_thermal_conf_str",
    "_thermal_entry_state", "_thermal_rate_projection_locked",
    "_thermal_rate_projection_unguarded", "_thermal_history_record",
    "_thermal_incident_dir", "_thermal_incident_journal_start",
    "_thermal_incident_journal_append", "_thermal_incident_journal_due",
    "_thermal_incident_tick", "_thermal_incident_persist", "_thermal_incident_cleanup",
    "_thermal_history_body", "_thermal_wake_sampler",
    # HELM-219: per-backend slot scopes + tier base_url resolution
    "_thermal_backend_labels", "_thermal_backend_limits_for", "_tier_ollama_base",
}
_WANTED_CLASSES = {"WaitingRoom", "ThermalGate"}
_WANTED_CONSTS = {
    "_THERMAL_DEFER_ERROR", "_THERMAL_ROSTER_EXCLUDE", "_DEFER_DEFAULTS",
    "_PRESSURE_DEFAULTS", "_PRESSURE_SEVERITY", "_PRESSURE_MESSAGES", "_PRESSURE_HIST",
    "_PRESSURE_STATE_LOCK", "_PRESSURE_LATENCY_SAMPLES", "_PRESSURE_LATENCY_LOCK",
    "_OLLAMA_OUTCOMES", "_OLLAMA_OUTCOMES_LOCK", "_OLLAMA_5XX_WINDOW_SECS",
    "_THERMAL_SYSFS_ROOT", "_THERMAL_FAIL_LOG_INTERVAL_S", "_THERMAL_STATE_LOCK", "_THERMAL",
    # HELM-114 FIX-NOW: roster floor + fault counter used by _is_memory_critical_caller
    "_MEMORY_ROSTER_MIN", "_MEMORY_ROSTER_FAULT_LOCK", "_MEMORY_ROSTER_FAULT",
    "_MEMORY_ROSTER_LOG_INTERVAL_S", "_MEMORY_ROSTER_FALLBACK", "_MEMORY_ROSTER_FIX",
    "_MEMORY_ROSTER_KEY", "_MEMORY_ROSTER_MAX",  # ST-004 D2
    "_WR_PAYLOAD_KEYS", "_LANE_AGING_STEP_DEFAULT", "_LANE_AGING_FLOOR", "_LANE_AGING_FAULT_LOGGED",
    "_CONF_BAD_VALUE_LOCK", "_CONF_BAD_VALUE_FAULT", "_CONF_BAD_VALUE_LOG_INTERVAL_S",
    "_THERMAL_GATE", "_THERMAL_HOLD_ERROR", "_THERMAL_ZONE_ORDER",  # HELM-178
    "_CLIENT_GONE_ERROR",  # HELM-217
    "_THERMAL_PROC_STAT", "_THERMAL_PROC_MEMINFO", "_THERMAL_SAMPLE_EVENT_ZONES",  # v3
    "_MEMSTAT_PSI_PATH", "_MEMSTAT_ZRAM_MM_STAT", "_MEMSTAT_KEYS",  # HELM-292
    "_GPU_UTIL_LOCK", "_GPU_UTIL",
    # v2.7 (HELM-182)
    "_THERMAL_WAKE_EVENT", "_THERMAL_INCIDENT_LOCK", "_THERMAL_INCIDENT",
    "_THERMAL_INCIDENT_LAST_CLEANUP",
    "_BACKEND_LIMIT_DEFAULTS",  # HELM-219
}


def _load_namespace():
    src_path = next((Path(p) for p in _SEARCH if p and Path(p).exists()), None)
    assert src_path is not None, f"no proxy source found in {_SEARCH!r}"
    tree = ast.parse(src_path.read_text())
    keep = []
    for node in tree.body:
        if ((isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS)
                or (isinstance(node, ast.ClassDef) and node.name in _WANTED_CLASSES)):
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got_funcs = {n.name for n in keep if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    missing = (_WANTED_FUNCS | _WANTED_CLASSES) - got_funcs
    assert not missing, f"missing from {src_path}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events = []
    ns = {
        "__name__": "helm_thermal_test_ns",
        "os": os, "time": time, "threading": threading, "itertools": itertools,
        "_collections": collections, "Path": Path,
        "json": json, "uuid": uuid, "datetime": datetime, "timezone": timezone,  # v2.7 history/incidents
        "_conf": {},
        # The live-shaped generated file: never_cloud (decision 20260904 MEMSYSTEM) plus the
        # ST-004 D2 memory_roster key the sync now emits (review F-02).
        "_priorities": {"never_cloud": ["example-memory", "example-memory-search", "example-memory-augment", "example-memory-index",
                                        "example-memory-chain", "example-memory-bridge", "embed"],
                        "memory_roster": ["example-memory", "example-memory-search", "example-memory-augment", "example-memory-index",
                                          "example-memory-chain", "example-memory-bridge"]},
        "log_line": lambda ev: events.append(dict(ev)),
        "_gpu_blocked": lambda: (False, ""),
    }
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(mod, str(src_path), "exec"), ns)  # noqa: S102 — harness precedent (test_helm73)
    ns["_events"] = events
    # The proxy binds _WAITING_ROOM at module level from a different constant;
    # give the namespace its own room at the live cap (WAITING_ROOM_CAP=4).
    ns["_WAITING_ROOM"] = ns["WaitingRoom"](cap=4, admit_timeout=180.0)
    return ns


@pytest.fixture
def ns(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    return _load_namespace()


# v3 table (decision 20260926) pinned via config, so tests of the RED-dwell / cadence MECHANISM keep
# exercising a non-zero dwell after v4 (decision 20260927) made the DEFAULT dwell 0 s.
_V3_CONF = {"HELM_PRESSURE_THERMAL_YELLOW_C": "86", "HELM_PRESSURE_THERMAL_ORANGE_C": "89",
            "HELM_PRESSURE_THERMAL_RED_C": "93", "HELM_THERMAL_YELLOW_EXIT_C": "84",
            "HELM_THERMAL_ORANGE_EXIT_C": "87", "HELM_THERMAL_RED_EXIT_C": "90",
            "HELM_THERMAL_RED_EXIT_HOLD_S": "15", "HELM_THERMAL_SAMPLE_ORANGE_S": "2"}


@pytest.fixture
def ns_v3(ns):
    ns["_conf"].update(_V3_CONF)
    return ns


def _write_zones(tmp_path, temps_c):
    """Create thermal_zoneN/temp files (millidegrees) and return the file list."""
    files = []
    for i, c in enumerate(temps_c):
        d = tmp_path / f"thermal_zone{i}"
        d.mkdir()
        p = d / "temp"
        p.write_text(f"{round(c * 1000)}\n")
        files.append(p)
    return files


def _point_zones_at(ns, files):
    ns["_thermal_zone_files"] = lambda root=None: list(files)


def _thresholds(ns):
    return ns["_thermal_thresholds"]()


# --------------------------------------------------------------------------
# WaitingRoom: thermal ceiling
# --------------------------------------------------------------------------

def test_effective_cap_is_min_of_configured_and_thermal(ns):
    wr = ns["WaitingRoom"](cap=4)
    assert wr.effective_cap() == 4
    wr.set_thermal_cap(2)
    assert wr.effective_cap() == 2
    wr.set_thermal_cap(9)          # a ceiling can never RAISE admission
    assert wr.effective_cap() == 4
    wr.set_thermal_cap(0)          # floor of 1: memory-critical work still trickles
    assert wr.effective_cap() == 1
    wr.set_thermal_cap(None)
    assert wr.effective_cap() == 4


def test_snapshot_reports_effective_and_configured_caps(ns):
    wr = ns["WaitingRoom"](cap=4)
    s = wr.snapshot()
    assert s["cap"] == 4 and s["cap_configured"] == 4 and s["thermal_cap"] is None
    wr.set_thermal_cap(2)
    s = wr.snapshot()
    assert s["cap"] == 2 and s["cap_configured"] == 4 and s["thermal_cap"] == 2


def test_admit_enforces_thermal_ceiling_and_releases_when_cleared(ns):
    wr = ns["WaitingRoom"](cap=4)
    wr.set_thermal_cap(2)
    assert wr.admit("m", "P3", alive=lambda: False) is True
    assert wr.admit("m", "P3", alive=lambda: False) is True
    # Third admit would wait (HELM-195c: no bound); a caller that hangs up is
    # dropped with None — it is over the ceiling and never takes a slot.
    assert wr.admit("m", "P3", alive=lambda: False) is None
    assert wr.snapshot()["inflight"] == {"m": 2}
    # Clearing the ceiling admits immediately (cap back to 4, 2 in flight).
    t0 = time.monotonic()
    wr.set_thermal_cap(None)
    assert wr.admit("m", "P3", alive=lambda: False) is True
    assert time.monotonic() - t0 < 1.0
    assert wr.snapshot()["inflight"] == {"m": 3}


def test_set_thermal_cap_wakes_a_blocked_waiter(ns):
    wr = ns["WaitingRoom"](cap=4)
    wr.set_thermal_cap(1)
    assert wr.admit("m", "P2", timeout=1) is True
    result = {}

    def waiter():
        result["ok"] = wr.admit("m", "P2", timeout=10)

    th = threading.Thread(target=waiter)
    th.start()
    time.sleep(0.2)
    assert "ok" not in result  # still blocked under the ceiling
    wr.set_thermal_cap(None)   # raising the ceiling must wake it
    th.join(timeout=3)
    assert result.get("ok") is True


# --------------------------------------------------------------------------
# Pure pieces
# --------------------------------------------------------------------------

def test_read_thermal_zones_parses_millidegrees_and_max(ns, tmp_path):
    files = _write_zones(tmp_path, [89.8, 81.9, 96.15])
    r = ns["_read_thermal_zones"](files)
    assert r["zones"] == {"thermal_zone0": 89.8, "thermal_zone1": 81.9, "thermal_zone2": 96.2}
    assert r["max_c"] == 96.2
    assert r["errors"] == {}


def test_read_thermal_zones_failure_is_distinguishable_by_shape(ns, tmp_path):
    files = _write_zones(tmp_path, [90.0])
    files.append(tmp_path / "thermal_zone7" / "temp")      # missing
    (tmp_path / "thermal_zone8").mkdir()
    (tmp_path / "thermal_zone8" / "temp").write_text("garbage\n")
    files.append(tmp_path / "thermal_zone8" / "temp")
    r = ns["_read_thermal_zones"](files)
    assert r["max_c"] == 90.0 and set(r["errors"]) == {"thermal_zone7", "thermal_zone8"}
    # NOTHING readable => max_c is None, never 0.0 (five-point rule #2).
    r = ns["_read_thermal_zones"]([tmp_path / "nope" / "temp"])
    assert r["max_c"] is None and r["zones"] == {} and "nope" in r["errors"]


def test_thermal_thresholds_defaults_and_conf_override(ns):
    # HELM-178 v4 (decision 20260927): YELLOW 87/85, ORANGE 90/88 sampled 1 s, RED 92.5 / leave <90
    # with ZERO dwell; GREEN = anything below 85. v3 was 86/89/93 entry, 84/87/90 exit, 15 s dwell.
    t = _thresholds(ns)
    assert (t["th_yellow"], t["th_orange"], t["th_red"]) == (87.0, 90.0, 92.5)
    assert (t["th_yellow_exit"], t["th_orange_exit"], t["th_red_exit"]) == (85.0, 88.0, 90.0)
    assert t["th_red_hold_s"] == 0.0
    assert t["sample_s"] == {"GREEN": 10.0, "YELLOW": 4.0, "ORANGE": 1.0, "RED": 1.0, "UNKNOWN": 2.0}
    assert t["limit"] == {"GREEN": 4, "YELLOW": 3, "ORANGE": 1, "RED": 0, "UNKNOWN": 1}
    assert (t["yellow_low_limit"], t["orange_low_limit"], t["low_prio_min"]) == (1, 1, 5)
    assert (t["hold_timeout_s"], t["hold_timeout_memory_s"]) == (120.0, 60.0)
    assert (t["th_orange_cap"], t["th_red_cap"], t["th_ttl"]) == (3, 2, 2.0)
    ns["_conf"].update({"HELM_PRESSURE_THERMAL_RED_C": "97.5", "HELM_THERMAL_RED_CAP": "1",
                        "HELM_THERMAL_LIMIT_GREEN": "6"})
    t = _thresholds(ns)
    assert t["th_red"] == 97.5 and t["th_red_cap"] == 1 and t["limit"]["GREEN"] == 6


@pytest.mark.parametrize("max_c,expected", [
    (64.3, "GREEN"), (86.9, "GREEN"),
    (87.0, "YELLOW"), (89.9, "YELLOW"),
    (90.0, "ORANGE"), (92.4, "ORANGE"),
    (92.5, "RED"), (95.0, "RED"), (104.8, "RED"),
])
def test_raw_state_rising_bands(ns, max_c, expected):
    """Entry boundary of every zone (>= enters)."""
    assert ns["_thermal_raw_state"](max_c, "GREEN", _thresholds(ns)) == expected


def test_raw_state_unknown_when_no_reading(ns):
    assert ns["_thermal_raw_state"](None, "YELLOW", _thresholds(ns)) == "UNKNOWN"
    # UNKNOWN never promotes the pressure fold (the box-wide limit handles it).
    assert ns["_more_severe"]("GREEN", "UNKNOWN") == "GREEN"
    assert "UNKNOWN" not in ns["_PRESSURE_SEVERITY"]


def test_raw_state_exit_boundaries_per_zone(ns):
    """Leave boundary of every zone (< leaves), and cascade on the way down."""
    t = _thresholds(ns)
    f = ns["_thermal_raw_state"]
    # v4 (decision 20260927). YELLOW: held at 85.0, left at 84.9 (GREEN = anything below 85).
    assert f(85.0, "YELLOW", t) == "YELLOW"
    assert f(84.9, "YELLOW", t) == "GREEN"
    # ORANGE: held at 88.0; 87.9 cascades to YELLOW (>= 85); 84.9 -> GREEN.
    assert f(88.0, "ORANGE", t) == "ORANGE"
    assert f(87.9, "ORANGE", t) == "YELLOW"
    assert f(84.9, "ORANGE", t) == "GREEN"
    # RED (dwell aside): held at 90.0; 89.9 cascades to ORANGE (>= 88), 87.9 -> YELLOW.
    assert f(90.0, "RED", t) == "RED"
    assert f(89.9, "RED", t) == "ORANGE"
    assert f(87.9, "RED", t) == "YELLOW"
    assert f(84.0, "RED", t) == "GREEN"
    # Hysteresis never blocks RISING; a prior UNKNOWN has no hold.
    assert f(92.5, "YELLOW", t) == "RED"
    assert f(88.0, "UNKNOWN", t) == "YELLOW"


def test_next_state_red_needs_15s_continuously_below_90(ns_v3):
    ns = ns_v3
    t = _thresholds(ns)
    f = ns["_thermal_next_state"]
    st, since = f(89.5, "RED", None, 100.0, t)
    assert (st, since) == ("RED", 100.0)                  # timer starts
    st, since = f(89.5, "RED", since, 114.9, t)
    assert (st, since) == ("RED", 100.0)                  # 14.9 s: still RED
    st, since = f(90.0, "RED", since, 115.0, t)
    assert (st, since) == ("RED", None)                   # a sample >= 90 RESETS
    st, since = f(89.0, "RED", since, 116.0, t)
    assert (st, since) == ("RED", 116.0)
    st, since = f(89.0, "RED", since, 131.0, t)
    assert (st, since) == ("ORANGE", None)                # 15 s held -> leave (cascade)
    # An unreadable sensor while RED holds RED and resets the timer.
    assert f(None, "RED", 116.0, 140.0, t) == ("RED", None)
    # Outside RED the timer is never set.
    assert f(89.0, "ORANGE", None, 1.0, t) == ("ORANGE", None)
    assert f(None, "ORANGE", None, 1.0, t) == ("UNKNOWN", None)


def test_cap_for_state(ns):
    t = _thresholds(ns)
    f = ns["_thermal_cap_for"]
    assert f("GREEN", t) is None and f("YELLOW", t) is None and f("UNKNOWN", t) is None
    assert f("ORANGE", t) == 3 and f("RED", t) == 2


def test_limits_for_state_follow_the_table_and_unknown_is_not_green(ns):
    t = _thresholds(ns)
    f = ns["_thermal_limits_for"]
    assert f("GREEN", t, True) == (4, 3)      # R2 S-8 (operator ruling A): P5-P7 capped at 3 of 4 in GREEN
    assert f("YELLOW", t, True) == (3, 1)
    assert f("ORANGE", t, True) == (1, 1)     # v3: P5-P7 sub-limit explicit in ORANGE too
    assert f("RED", t, True) == (0, None)
    assert f("UNKNOWN", t, True) == (1, None)
    assert f("RED", t, False) == (None, None)             # kill switch off


# --------------------------------------------------------------------------
# _thermal_update: state machine + gate / legacy WaitingRoom side effects
# --------------------------------------------------------------------------

def _legacy(ns):
    """Kill switch off: the legacy per-model WaitingRoom ceiling applies."""
    ns["_conf"]["HELM_THERMAL_GLOBAL_ENABLED"] = "false"


def test_update_hot_applies_red_cap_then_cools_with_dwell_legacy(ns_v3, tmp_path):
    ns = ns_v3
    _legacy(ns)
    files = _write_zones(tmp_path, [96.1, 82.0])
    _point_zones_at(ns, files)
    wr = ns["_WAITING_ROOM"]
    now = 1000.0
    out = ns["_thermal_update"](now)
    assert out["thermal_state"] == "RED" and out["thermal_max_c"] == 96.1
    assert out["thermal_cap"] == 2 and wr.effective_cap() == 2
    assert out["thermal_zones_read"] == 2 and out["thermal_enabled"] is True
    assert out["thermal_global_enabled"] is False and out["thermal_global_limit"] is None
    kinds = [e["event"] for e in ns["_events"]]
    assert "thermal_transition" in kinds and "helm_thermal_cap" in kinds
    cap_ev = next(e for e in ns["_events"] if e["event"] == "helm_thermal_cap")
    assert cap_ev["from"] is None and cap_ev["to"] == 2
    # 92.0: still RED (>= 90).
    files[0].write_text("92000\n")
    assert ns["_thermal_update"](now + 10)["thermal_state"] == "RED"
    # 89.5: below 90 but the dwell has only started.
    files[0].write_text("89500\n")
    out = ns["_thermal_update"](now + 20)
    assert out["thermal_state"] == "RED" and wr.effective_cap() == 2
    assert out["thermal_red_cool_since_s"] == 0.0
    # 16 s later, still 89.5 -> leaves RED, cascades to ORANGE (89.5 >= 87, v3).
    out = ns["_thermal_update"](now + 36)
    assert out["thermal_state"] == "ORANGE" and out["thermal_cap"] == 3
    # 83: from ORANGE all the way to GREEN (< YELLOW exit 84); ceiling cleared.
    files[0].write_text("83000\n")
    out = ns["_thermal_update"](now + 40)
    assert out["thermal_state"] == "GREEN" and out["thermal_cap"] is None
    assert wr.effective_cap() == 4 and wr.thermal_cap is None


def test_update_orange_applies_orange_cap_and_min_with_configured_legacy(ns, tmp_path):
    _legacy(ns)
    files = _write_zones(tmp_path, [91.0])
    _point_zones_at(ns, files)
    wr = ns["_WAITING_ROOM"]
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_state"] == "ORANGE" and out["thermal_cap"] == 3
    assert wr.effective_cap() == 3
    wr.set_cap(2)  # a LOWER configured cap wins over the thermal ceiling
    assert wr.effective_cap() == 2


def test_update_global_mode_never_sets_the_per_model_ceiling(ns, tmp_path):
    """HELM-178: the box-wide limit REPLACES the per-model thermal ceiling."""
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_state"] == "RED" and out["thermal_cap"] is None
    assert out["thermal_global_enabled"] is True and out["thermal_global_limit"] == 0
    assert ns["_WAITING_ROOM"].effective_cap() == 4
    g = ns["_THERMAL_GATE"].snapshot()
    assert g["state"] == "RED" and g["limit"] == 0 and g["max_c"] == 97.0


def test_update_ttl_caches_sysfs_reads(ns, tmp_path):
    files = _write_zones(tmp_path, [90.0])
    _point_zones_at(ns, files)
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_max_c"] == 90.0
    files[0].write_text("97000\n")
    # Within the 2s TTL: cached value, no re-read.
    assert ns["_thermal_update"](1001.0)["thermal_max_c"] == 90.0
    # force=True (the sampler) always re-reads.
    assert ns["_thermal_update"](1001.5, force=True)["thermal_max_c"] == 97.0
    files[0].write_text("80000\n")
    # Past the TTL: re-read.
    out = ns["_thermal_update"](1004.0)
    assert out["thermal_max_c"] == 80.0


def test_update_cached_reads_do_not_advance_the_red_dwell(ns_v3, tmp_path):
    ns = ns_v3
    """The dwell counts fresh samples only: a cached snapshot is not a sample."""
    files = _write_zones(tmp_path, [95.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](1000.0, force=True)
    files[0].write_text("89000\n")
    ns["_thermal_update"](1001.0, force=True)          # dwell starts at 1001
    files[0].write_text("91000\n")
    ns["_thermal_update"](1002.0, force=True)          # >= 90: reset
    files[0].write_text("89000\n")
    out = ns["_thermal_update"](1017.0, force=True)    # new timer starts at 1017
    assert out["thermal_state"] == "RED"
    out = ns["_thermal_update"](1032.0, force=True)
    assert out["thermal_state"] == "ORANGE"


def test_update_read_failure_is_unknown_logged_counted(ns_v3, tmp_path):
    ns = ns_v3
    _legacy(ns)
    files = _write_zones(tmp_path, [92.5])      # ORANGE, legacy cap 3
    _point_zones_at(ns, files)
    wr = ns["_WAITING_ROOM"]
    ns["_thermal_update"](1000.0)
    assert wr.effective_cap() == 3
    # Zones vanish: UNKNOWN, legacy cap cleared, failure counted + logged with the error.
    _point_zones_at(ns, [tmp_path / "gone" / "temp"])
    out = ns["_thermal_update"](1010.0)
    assert out["thermal_state"] == "UNKNOWN" and out["thermal_max_c"] is None
    assert out["thermal_read_failures"] == 1 and out["thermal_cap"] is None
    assert wr.effective_cap() == 4
    fails = [e for e in ns["_events"] if e["event"] == "helm_thermal_read_failed"]
    assert len(fails) == 1 and "gone" in fails[0]["errors"]
    assert [e for e in ns["_events"] if e["event"] == "thermal_unknown"]   # logged loudly
    # Second failure inside the 60s log throttle: counted, not re-logged.
    out = ns["_thermal_update"](1020.0)
    assert out["thermal_read_failures"] == 2
    assert len([e for e in ns["_events"] if e["event"] == "helm_thermal_read_failed"]) == 1


def test_update_unknown_holds_box_wide_limit_at_one(ns, tmp_path):
    """HELM-178: UNKNOWN must not read as GREEN — limit 1 (ORANGE-equivalent)."""
    _point_zones_at(ns, [tmp_path / "gone" / "temp"])
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_state"] == "UNKNOWN" and out["thermal_global_limit"] == 1
    assert ns["_THERMAL_GATE"].snapshot()["limit"] == 1
    assert out["thermal_sample_interval_s"] == 2.0


def test_update_unreadable_sensor_while_red_stays_red(ns, tmp_path):
    files = _write_zones(tmp_path, [95.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](1000.0)
    _point_zones_at(ns, [tmp_path / "gone" / "temp"])
    out = ns["_thermal_update"](1100.0, force=True)
    assert out["thermal_state"] == "RED" and out["thermal_max_c"] is None
    assert ns["_THERMAL_GATE"].snapshot()["limit"] == 0


def test_update_never_raises_into_dispatch(ns):
    def boom(root=None):
        raise RuntimeError("sysfs exploded")
    ns["_thermal_zone_files"] = boom
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_state"] == "UNKNOWN" and out["thermal_read_failures"] == 1
    errs = [e for e in ns["_events"] if e["event"] == "helm_thermal_update_error"]
    assert len(errs) == 1 and "sysfs exploded" in errs[0]["error"]


def test_update_signal_disabled_reports_disabled_and_clears_stale_cap(ns, tmp_path):
    _legacy(ns)
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    wr = ns["_WAITING_ROOM"]
    ns["_thermal_update"](1000.0)
    assert wr.effective_cap() == 2
    ns["_conf"]["HELM_PRESSURE_THERMAL_ENABLED"] = "false"   # runtime /reload flip
    out = ns["_thermal_update"](1005.0)
    assert out["thermal_enabled"] is False and out["thermal_state"] == "UNKNOWN"
    assert out["thermal_cap"] is None and wr.effective_cap() == 4


def test_update_signal_disabled_lifts_the_box_wide_limit(ns, tmp_path):
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](1000.0)
    assert ns["_THERMAL_GATE"].snapshot()["limit"] == 0
    ns["_conf"]["HELM_PRESSURE_THERMAL_ENABLED"] = "false"
    ns["_thermal_update"](1005.0)
    assert ns["_THERMAL_GATE"].snapshot()["limit"] is None


def test_update_pressure_master_flag_off_disables_enforcement_too(ns, tmp_path):
    """Review FILE 4: HELM_PRESSURE_ENABLED=false hides /v1/pressure and the
    headers, so the thermal ceiling must not be enforced invisibly."""
    _legacy(ns)
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    wr = ns["_WAITING_ROOM"]
    ns["_thermal_update"](1000.0)
    assert wr.effective_cap() == 2
    ns["_conf"]["HELM_PRESSURE_ENABLED"] = "false"
    out = ns["_thermal_update"](1005.0)
    assert out["thermal_enabled"] is False and out["thermal_cap"] is None
    assert wr.effective_cap() == 4 and ns["_THERMAL"]["cap_applied"] is None
    assert ns["_THERMAL_GATE"].snapshot()["limit"] is None


def test_update_partial_zone_error_is_surfaced_and_logged(ns, tmp_path):
    """Review FILE 5: one unreadable (hot) zone must not yield a silent,
    confident GREEN from the cool ones."""
    files = _write_zones(tmp_path, [85.0, 84.0])
    files.append(tmp_path / "thermal_zone9" / "temp")   # the missing one
    _point_zones_at(ns, files)
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_state"] == "GREEN" and out["thermal_max_c"] == 85.0
    assert out["thermal_zones_read"] == 2 and "thermal_zone9" in out["thermal_zone_errors"]
    assert out["thermal_read_failures"] == 0      # not a TOTAL failure
    ev = [e for e in ns["_events"] if e["event"] == "helm_thermal_read_failed"]
    assert len(ev) == 1 and "thermal_zone9" in ev[0]["errors"] and ev[0]["zones_read"] == 2
    # Throttled: a second call inside 60s does not re-log.
    ns["_conf"]["HELM_PRESSURE_THERMAL_TTL_S"] = "0"
    ns["_thermal_update"](1010.0)
    assert len([e for e in ns["_events"] if e["event"] == "helm_thermal_read_failed"]) == 1


def test_update_concurrent_callers_never_leave_waitingroom_and_record_divergent(ns, tmp_path):
    """Review FIX-NOW 2 invariant (legacy ceiling): with TTL=0 and temperatures
    alternating hot/cool under N racing callers, WaitingRoom.thermal_cap must
    equal _THERMAL["cap_applied"] at the end. RED dwell set to 0 so the
    alternation actually crosses the RED boundary both ways."""
    _legacy(ns)
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    ns["_conf"]["HELM_PRESSURE_THERMAL_TTL_S"] = "0"
    ns["_conf"]["HELM_THERMAL_RED_EXIT_HOLD_S"] = "0"
    wr = ns["_WAITING_ROOM"]
    stop = threading.Event()
    seen = []

    def flipper():
        i = 0
        while not stop.is_set():
            files[0].write_text("97000\n" if i % 2 == 0 else "80000\n")
            i += 1
            time.sleep(0.001)

    def caller():
        while not stop.is_set():
            ns["_thermal_update"]()
            seen.append(1)

    threads = [threading.Thread(target=flipper)] + [threading.Thread(target=caller) for _ in range(6)]
    for th in threads:
        th.start()
    time.sleep(1.0)
    stop.set()
    for th in threads:
        th.join(timeout=5)
    assert len(seen) > 100
    files[0].write_text("80000\n")
    ns["_thermal_update"]()
    assert wr.thermal_cap == ns["_THERMAL"]["cap_applied"] is None
    files[0].write_text("97000\n")
    ns["_thermal_update"]()
    assert wr.thermal_cap == ns["_THERMAL"]["cap_applied"] == 2


def test_update_deschedule_between_decision_and_apply_cannot_strand_a_ceiling(ns, tmp_path):
    """Review FIX-NOW 2, deterministic reproduction (legacy ceiling): the
    WaitingRoom write for a NON-None cap sleeps before taking effect, as if
    thread A were descheduled there. With the apply INSIDE the thermal lock, B
    cannot enter until A's apply has landed, and the two records agree."""
    _legacy(ns)
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    ns["_conf"]["HELM_PRESSURE_THERMAL_TTL_S"] = "0"
    ns["_conf"]["HELM_THERMAL_RED_EXIT_HOLD_S"] = "0"
    wr = ns["_WAITING_ROOM"]
    real_set = wr.set_thermal_cap

    def slow_set(cap):
        if cap is not None:
            time.sleep(0.3)      # thread A descheduled between decision and apply
        real_set(cap)
    wr.set_thermal_cap = slow_set

    a = threading.Thread(target=lambda: ns["_thermal_update"]())   # reads 97 -> cap 2
    a.start()
    time.sleep(0.05)                                                # A is inside the gap
    files[0].write_text("80000\n")
    ns["_thermal_update"]()                                         # B: reads 80 -> cap None
    a.join(timeout=5)
    wr.set_thermal_cap = real_set
    assert wr.thermal_cap == ns["_THERMAL"]["cap_applied"], (
        f"stranded ceiling: WaitingRoom.thermal_cap={wr.thermal_cap} "
        f"cap_applied={ns['_THERMAL']['cap_applied']}")


def test_update_cap_disabled_keeps_state_fold_but_never_lowers_cap(ns, tmp_path):
    _legacy(ns)
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    ns["_conf"]["HELM_THERMAL_CAP_ENABLED"] = "0"
    out = ns["_thermal_update"](1000.0)
    assert out["thermal_state"] == "RED" and out["thermal_cap"] is None
    assert ns["_WAITING_ROOM"].effective_cap() == 4


def test_update_emits_thermal_transition_with_context(ns, tmp_path):
    files = _write_zones(tmp_path, [80.0, 92.3])
    _point_zones_at(ns, files)
    ns["_thermal_update"](1000.0)
    ev = [e for e in ns["_events"] if e["event"] == "thermal_transition"]
    assert len(ev) == 1
    e = ev[0]
    assert e["from"] == "GREEN" and e["to"] == "ORANGE" and e["max_c"] == 92.3
    assert e["hottest_zone"] == "thermal_zone1"
    assert e["inflight"] == 0 and e["queued"] == 0 and e["limit"] == 1
    # No change -> no event.
    ns["_thermal_update"](1010.0)
    assert len([e for e in ns["_events"] if e["event"] == "thermal_transition"]) == 1


# --------------------------------------------------------------------------
# HELM-178: ThermalGate — box-wide limit, ordering, sub-limit, bounded wait
# --------------------------------------------------------------------------

def _gate(ns, state="GREEN", limit=4, low=None):
    g = ns["ThermalGate"]()
    g.configure(state, limit, low, 5, 80.0)
    return g


def test_gate_box_wide_limit_counts_across_models_and_paths(ns):
    g = _gate(ns, "YELLOW", 3)
    toks = [g.acquire(2, alive=lambda: False)[0] for _ in range(3)]
    assert all(toks) and g.snapshot()["inflight"] == 3
    tok, info = g.acquire(2, alive=lambda: False)
    assert tok is None
    assert info["client_gone"] is True
    assert info["limit"] == 3 and info["inflight"] == 3 and info["state"] == "YELLOW"
    g.release(toks[0])
    assert g.acquire(2, alive=lambda: False)[0] is not None
    g.release(toks[0])                                  # double release is a no-op
    assert g.snapshot()["inflight"] == 3


def test_gate_red_admits_exactly_one_memory_caller_nobody_else(ns):
    """decision 20261006 (HELM-201 session): memory-roster callers own ONE reserved slot
    in RED (HELM-216, decision 20261008: RED ONLY — no reserve in GREEN/YELLOW/ORANGE).
    RED limit 0 => exactly the reserve runs for memory; non-memory waits. Replaces the pre-20261006 "RED admits nobody" rule (and the
    bounded-wait refusal it asserted, which HELM-195c switched off)."""
    g = ns["ThermalGate"]()
    g.configure("RED", 0, None, 5, 95.0, memory_reserve=1)
    tok, info = g.acquire(1, memory=True)
    assert tok is not None and info is None
    s = g.snapshot()
    assert s["inflight"] == 1 and s["inflight_memory"] == 1 and s["memory_reserve"] == 1
    got = {}
    th_mem = threading.Thread(target=lambda: got.update(mem=g.acquire(1, memory=True)), daemon=True)
    th_app = threading.Thread(target=lambda: got.update(app=g.acquire(1)), daemon=True)
    th_mem.start(); th_app.start()
    time.sleep(0.3)
    assert "mem" not in got and "app" not in got and g.snapshot()["queued"] == 2
    g.release(tok)
    th_mem.join(timeout=3)
    assert got["mem"][0] is not None            # the reserve passes to the next memory waiter
    time.sleep(0.2)
    assert "app" not in got                      # non-memory never runs in RED
    # Running jobs are not touched by a limit drop: acquire in GREEN, drop to RED.
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1)
    th_app.join(timeout=3)
    assert got["app"][0] is not None
    held = g.acquire(3)[0]
    g.configure("RED", 0, None, 5, 95.0, memory_reserve=1)
    assert g.snapshot()["inflight"] == 3
    for t_ in (got["mem"][0], got["app"][0], held):
        g.release(t_)
    assert g.snapshot()["inflight"] == 0 and g.snapshot()["inflight_memory"] == 0


def test_gate_waiter_is_admitted_when_the_zone_cools(ns):
    g = _gate(ns, "RED", 0)
    result = {}
    th = threading.Thread(target=lambda: result.update(r=g.acquire(4, timeout=5)))
    th.start()
    time.sleep(0.2)
    assert g.snapshot()["queued"] == 1
    g.configure("ORANGE", 1, None, 5, 90.5)
    th.join(timeout=3)
    assert result["r"][0] is not None and g.snapshot()["waited_total"] == 1


def test_gate_memory_callers_get_priority_order_when_a_slot_opens(ns):
    g = _gate(ns, "ORANGE", 1)
    held = g.acquire(3, timeout=1)[0]
    order = []

    def waiter(name, prio, memory):
        tok, _ = g.acquire(prio, memory=memory, timeout=5)
        order.append(name)
        time.sleep(0.05)
        g.release(tok)

    ths = [threading.Thread(target=waiter, args=("p1-app", 1, False)),
           threading.Thread(target=waiter, args=("p6-app", 6, False))]
    for th in ths:
        th.start()
    time.sleep(0.1)
    thm = threading.Thread(target=waiter, args=("example-memory", 2, True))   # arrives LAST
    thm.start()
    time.sleep(0.1)
    g.release(held)
    for th in ths + [thm]:
        th.join(timeout=5)
    assert order == ["example-memory", "p1-app", "p6-app"]


def test_gate_yellow_low_priority_sublimit(ns):
    g = _gate(ns, "YELLOW", 3, low=1)
    low1 = g.acquire(6, alive=lambda: False)[0]
    assert low1 is not None
    # A second P5-P7 waits even though 2 of 3 slots are free ...
    tok, _ = g.acquire(5, alive=lambda: False)
    assert tok is None
    tok, _ = g.acquire(7, alive=lambda: False)
    assert tok is None
    # ... unset priority is P6 -> low too
    tok, _ = g.acquire(None, alive=lambda: False)
    assert tok is None
    # ... while a P4 and a P2 still get in (blocked low waiters never block them).
    assert g.acquire(4, alive=lambda: False)[0] is not None
    assert g.acquire(2, alive=lambda: False)[0] is not None
    assert g.snapshot()["inflight"] == 3 and g.snapshot()["inflight_low"] == 1
    g.release(low1)
    # Full at 3 total now? 2 in flight -> a low one fits again.
    assert g.acquire(6, alive=lambda: False)[0] is not None


def test_gate_blocked_low_waiter_does_not_block_higher_waiter(ns):
    g = _gate(ns, "YELLOW", 3, low=1)
    g.acquire(6, alive=lambda: False)
    res, stop = {}, threading.Event()
    th = threading.Thread(target=lambda: res.update(low=g.acquire(6, alive=lambda: not stop.is_set())))
    th.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    assert g.acquire(3, alive=lambda: False)[0] is not None
    assert time.monotonic() - t0 < 0.5
    stop.set()
    th.join(timeout=3)
    assert res["low"][0] is None and res["low"][1]["client_gone"] is True


def test_gate_disabled_limit_admits_and_still_counts(ns):
    g = _gate(ns, "RED", None)
    toks = [g.acquire(6, timeout=0.1)[0] for _ in range(10)]
    assert all(toks) and g.snapshot()["inflight"] == 10


def test_slot_acquire_red_waiter_that_hangs_up_gets_client_gone_shape(ns, tmp_path):
    """HELM-195c replaced the 503 THERMAL_HOLD bounded wait: a RED waiter waits until
    its caller hangs up, then gets the terminal CLIENT_GONE body (499), never an
    empty one."""
    files = _write_zones(tmp_path, [95.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](time.monotonic())
    ns["_client_alive"] = lambda: False
    tok, body = ns["_thermal_slot_acquire"]("example-cabinet", 3)
    assert tok is None
    assert body["error"] == ns["_CLIENT_GONE_ERROR"] and body["status"] == "dropped"
    assert body["where"] == "thermal_gate" and body["thermal_state"] == "RED"
    assert body["max_c"] == 95.0 and body["limit"] == 0
    assert isinstance(body["waited_ms"], int)
    assert body["message"]                               # never an empty result
    ev = [e for e in ns["_events"] if e["event"] == "client_gone"]
    assert len(ev) == 1 and ev[0]["agent_id"] == "example-cabinet"


def test_slot_acquire_timeout_is_ignored_hang_up_is_the_only_exit(ns, tmp_path):
    """HELM-195c: a caller timeout no longer bounds the wait; only a hang-up ends it."""
    files = _write_zones(tmp_path, [95.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](time.monotonic())
    ns["_client_alive"] = lambda: False
    t0 = time.monotonic()
    tok, body = ns["_thermal_slot_acquire"]("example-crawler-legacy", 6, timeout=0.2)   # timeout= kept on purpose
    assert tok is None and time.monotonic() - t0 < 2.0
    assert body["error"] == ns["_CLIENT_GONE_ERROR"]
    assert ns["_THERMAL_GATE"].snapshot()["hold_timeout_total"] == 0


def test_slot_acquire_green_admits_and_release_frees(ns, tmp_path):
    files = _write_zones(tmp_path, [70.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](time.monotonic())
    toks = [ns["_thermal_slot_acquire"]("a", 3)[0] for _ in range(4)]
    assert all(toks) and ns["_THERMAL_GATE"].snapshot()["inflight"] == 4
    for t in toks:
        ns["_thermal_slot_release"](t)
    ns["_thermal_slot_release"](None)
    assert ns["_THERMAL_GATE"].snapshot()["inflight"] == 0


def test_slot_acquire_second_backend_shares_the_same_limit(ns, tmp_path):
    """HELM-175 hook: the HF worker consumes the SAME box-wide slots."""
    files = _write_zones(tmp_path, [92.0])     # ORANGE -> 1
    _point_zones_at(ns, files)
    ns["_thermal_update"](time.monotonic())
    ns["_client_alive"] = lambda: False
    tok, _ = ns["_thermal_slot_acquire"]("hf-job", 3, backend="hf")
    assert tok is not None
    assert ns["_THERMAL_GATE"].snapshot()["inflight_by_backend"] == {"hf": 1}
    tok2, body = ns["_thermal_slot_acquire"]("chat", 3)
    assert tok2 is None and body["error"] == ns["_CLIENT_GONE_ERROR"] and body["backend"] == "ollama"


def test_retry_after_is_measured_from_episodes(ns_v3, tmp_path):
    ns = ns_v3
    files = _write_zones(tmp_path, [92.0])
    _point_zones_at(ns, files)
    ns["_thermal_update"](1000.0, force=True)          # ORANGE entered at 1000
    files[0].write_text("80000\n")
    ns["_thermal_update"](1012.0, force=True)          # left after 12 s
    files[0].write_text("92000\n")
    ns["_thermal_update"](1100.0, force=True)          # ORANGE again at 1100
    ms, src = ns["_thermal_retry_after_ms"]("ORANGE", now=1103.0)
    assert src == "measured" and ms == 9000           # 12 s median - 3 s elapsed
    # RED with no history: the 15 s dwell, never the 90 s constant.
    ms, src = ns["_thermal_retry_after_ms"]("RED", now=1103.0)
    assert src == "default" and ms == 15000


# --------------------------------------------------------------------------
# HELM-178: sampler cadence
# --------------------------------------------------------------------------

# v2.7 (HELM-182): cadence is temperature-driven — <80 C 10 s, >=80 C 5 s, >=84 C
# 0.5 s, >=YELLOW entry (87) 0.2 s, >=ORANGE entry (90) 0.1 s; UNKNOWN keeps the
# legacy 2 s. Measured 20260930: sysfs zones refresh at 10 Hz on the GB10.
@pytest.mark.parametrize("max_c,interval", [
    (70.0, 10.0), (81.0, 5.0), (85.0, 0.5), (88.5, 0.2), (91.5, 0.1), (95.0, 0.1), (None, 2.0),
])
def test_sampler_interval_follows_the_zone(ns, tmp_path, max_c, interval):
    if max_c is None:
        _point_zones_at(ns, [tmp_path / "gone" / "temp"])
    else:
        _point_zones_at(ns, _write_zones(tmp_path, [max_c]))
    stop = threading.Event()
    waits = []

    def fake_sleep(s):
        waits.append(s)
        stop.set()
    ns["_thermal_sampler_loop"](stop, sleep=fake_sleep)
    assert waits == [interval]
    assert ns["_THERMAL"]["sampler_runs"] == 1


def test_sampler_forces_fresh_reads_and_tracks_a_heating_box(ns_v3, tmp_path):
    ns = ns_v3
    files = _write_zones(tmp_path, [70.0])
    _point_zones_at(ns, files)
    temps = iter(["88500\n", "91500\n", "95000\n", "95000\n"])
    stop = threading.Event()
    waits = []

    def fake_sleep(s):
        waits.append(s)
        try:
            files[0].write_text(next(temps))
        except StopIteration:
            stop.set()
    ns["_thermal_sampler_loop"](stop, sleep=fake_sleep)
    # v2.7: 70 -> 10 s; 88.5 (>= v3 YELLOW 86) -> 0.2; 91.5 (>= v3 ORANGE 89) -> 0.1; 95 -> 0.1 x2
    assert waits == [10.0, 0.2, 0.1, 0.1, 0.1]


def test_sampler_survives_an_exception(ns, monkeypatch):
    calls = {"n": 0}
    real = ns["_thermal_update"]

    def flaky(now=None, force=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(now, force)
    ns["_thermal_update"] = flaky
    stop = threading.Event()
    waits = []

    def fake_sleep(s):
        waits.append(s)
        if len(waits) == 2:
            stop.set()
    ns["_thermal_sampler_loop"](stop, sleep=fake_sleep)
    assert ns["_THERMAL"]["sampler_errors"] == 1 and len(waits) == 2
    assert [e for e in ns["_events"] if e["event"] == "thermal_sampler_error"]


def test_thermal_metrics_counters(ns, tmp_path):
    _point_zones_at(ns, _write_zones(tmp_path, [95.0]))
    ns["_thermal_update"](1000.0)
    m = ns["_thermal_metrics"]()
    assert m["state"] == "RED" and m["global_limit"] == 0 and m["transitions_total"] == 1
    assert m["max_c"] == 95.0 and "hold_timeout_total" in m


# --------------------------------------------------------------------------
# End-to-end: /v1/pressure contract as consumers see it
# --------------------------------------------------------------------------

def test_pressure_state_folds_thermal_and_reports_effective_concurrency_legacy(ns, tmp_path):
    _legacy(ns)
    files = _write_zones(tmp_path, [97.2, 83.0, 88.0])
    _point_zones_at(ns, files)
    p = ns["_pressure_state"]()
    # Empty queue, no timeouts, no ollama 5xx — ONLY heat. It must read RED.
    assert p["queue_depth"] == 0 and p["waitingroom_state"] == "GREEN"
    assert p["ollama_state"] == "GREEN"
    assert p["thermal_state"] == "RED" and p["state"] == "RED"
    assert p["thermal_max_c"] == 97.2 and p["thermal_zones_read"] == 3
    assert p["max_concurrency"] == 2 and p["max_concurrency_configured"] == 4
    assert p["thermal_cap"] == 2
    assert p["admit_batch_work"] is False and p["admit_interactive_work"] is False
    assert p["retry_after_ms"] > 0
    assert p["message"] == ns["_PRESSURE_MESSAGES"]["RED"]
    h = ns["_pressure_headers"](p)
    assert h["X-HELM-Pressure-State"] == "RED"
    assert h["X-HELM-Thermal-State"] == "RED" and h["X-HELM-Thermal-Max-C"] == "97.2"


def test_pressure_exposes_box_wide_limit_and_measured_retry(ns_v3, tmp_path):
    ns = ns_v3
    files = _write_zones(tmp_path, [97.2, 83.0])
    _point_zones_at(ns, files)
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "RED" and p["state"] == "RED"
    assert p["thermal_global_enabled"] is True and p["thermal_global_limit"] == 0
    assert p["max_concurrency"] == 0 and p["thermal_inflight"] == 0 and p["thermal_queued"] == 0
    # v2.7 (HELM-182): RED samples at the 100 ms sensor floor, not the legacy 1 s.
    assert p["thermal_sample_interval_s"] == 0.1 and p["thermal_hottest_zone"] == "thermal_zone0"
    # HELM-169: not the 90 s constant while heat is the reason.
    assert p["retry_after_ms"] == 15000 and p["retry_after_source"] == "default"


def test_pressure_state_cooldown_enters_draining_then_green(ns, tmp_path):
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    ns["_conf"]["HELM_PRESSURE_THERMAL_TTL_S"] = "0"   # re-read every call
    ns["_conf"]["HELM_THERMAL_RED_EXIT_HOLD_S"] = "0"  # this test is about DRAINING, not the dwell
    # decision 20260929: the default dwell is now 0 (overlay off). The legacy overlay
    # is still available when configured — this test pins that path.
    ns["_conf"]["HELM_PRESSURE_DRAINING_STABLE_SECS"] = "120"
    assert ns["_pressure_state"]()["state"] == "RED"
    files[0].write_text("80000\n")
    p = ns["_pressure_state"]()
    # Existing DRAINING overlay takes over on the way down.
    assert p["thermal_state"] == "GREEN" and p["state"] == "DRAINING"
    assert p["max_concurrency"] == 4 and p["thermal_cap"] is None
    ns["_PRESSURE_HIST"]["draining_since"] -= 1000  # past the stable window
    assert ns["_pressure_state"]()["state"] == "GREEN"


def test_pressure_state_zero_dwell_default_skips_draining(ns, tmp_path):
    """decision 20260929 (runbook 20260929-helm-draining-dwell): default dwell is 0 —
    RED/ORANGE -> GREEN on the FIRST evaluation, no DRAINING, no one-poll residue."""
    assert ns["_PRESSURE_DEFAULTS"]["HELM_PRESSURE_DRAINING_STABLE_SECS"] == 0
    files = _write_zones(tmp_path, [97.0])
    _point_zones_at(ns, files)
    ns["_conf"]["HELM_PRESSURE_THERMAL_TTL_S"] = "0"
    ns["_conf"]["HELM_THERMAL_RED_EXIT_HOLD_S"] = "0"
    assert ns["_pressure_state"]()["state"] == "RED"
    files[0].write_text("80000\n")
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "GREEN" and p["state"] == "GREEN"
    assert p["retry_after_ms"] == 0 and p["admit_batch_work"] is True
    assert ns["_PRESSURE_HIST"]["draining_since"] is None
    # An ORANGE flap (the gpu_blocked-per-inference pattern) never yields DRAINING.
    ns["_conf"]["HELM_PRESSURE_DRAINING_STABLE_SECS"] = "0"   # explicit conf form
    for temp in ("91000\n", "80000\n", "91000\n", "80000\n"):
        files[0].write_text(temp)
        assert ns["_pressure_state"]()["state"] != "DRAINING"
    assert ns["_pressure_state"]()["state"] == "GREEN"


def test_pressure_state_unknown_thermal_does_not_promote(ns, tmp_path):
    _point_zones_at(ns, [tmp_path / "gone" / "temp"])
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "UNKNOWN" and p["state"] == "GREEN"
    assert p["thermal_max_c"] is None and p["thermal_read_failures"] == 1
    # ...but the box-wide limit holds at 1 (never GREEN's 4).
    assert p["max_concurrency"] == 1 and p["thermal_global_limit"] == 1


def test_pressure_state_existing_signals_still_win_when_more_severe(ns, tmp_path):
    files = _write_zones(tmp_path, [88.5])   # thermal YELLOW
    _point_zones_at(ns, files)
    # Force the ollama 5xx factor to RED (a 503 in the last 30s with volume).
    ns["_OLLAMA_OUTCOMES"].append((time.monotonic(), True, 503))
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "YELLOW" and p["ollama_state"] == "RED" and p["state"] == "RED"


# --------------------------------------------------------------------------
# RED policy (decision 2026-09-05): no fail-open past the ceiling except memory
# --------------------------------------------------------------------------

@pytest.mark.parametrize("agent_id,expected", [
    ("example-memory", True), ("Example-Memory-recall", True), ("example-memory-search-embed", True),
    ("example-memory-augment", True), ("example-memory-index-canon", True), ("example-memory-index-access", True),
    ("example-memory-chain", True), ("example-memory-bridge", True),
    # never_cloud's "embed" is a sovereignty fact AND the untagged-embed fallback
    # label — never an identity, never an exemption (review round 3 FIX-NOW 1).
    ("embed", False), ("example-grader-embed", False), ("example-app", False),
    # forward-only: a short agent_id that is a substring OF a roster key must not match.
    ("mem", False), ("th", False), ("spark", False),
    ("example-cabinet", False), ("vp-finance", False), ("openclaw", False),
    ("example-crawler", False), ("example-crawler-legacy-stage-b", False), ("operator", False),
    ("legacy", False), ("", False), (None, False),
])
def test_memory_critical_caller_uses_never_cloud_roster(ns, agent_id, expected):
    assert ns["_is_memory_critical_caller"](agent_id) is expected


@pytest.mark.parametrize("model,expected", [
    ("nomic-embed-text", True), ("nomic-embed-text:latest", True), ("NOMIC-EMBED-TEXT", True),
    ("helm/embed", False),   # HELM-237: resolves to qwen3-embedding (1024-dim), not Example-Memory's space
    ("mxbai-embed-large", False), ("text-embedding-3-small", False), ("", False), (None, False),
])
def test_memory_embed_model_space(ns, model, expected):
    """The untagged-/v1/embeddings identity mint is confined to Example-Memory's
    768-dim vector space; an untagged mxbai embed stays the "embed" label."""
    assert ns["_is_untagged_memory_embed_model"](model) is expected


def test_fallback_labels_do_not_grant_the_exemption_but_the_minted_identity_does(ns):
    f = ns["_is_memory_critical_caller"]
    assert f("embed") is False        # embed-handler fallback for everything else
    assert f("legacy") is False       # /api/chat fallback
    assert f("example-memory") is True    # minted for untagged /v1/chat + /v1/embeddings(nomic)


def test_roster_match_is_forward_only(ns):
    f = ns["_roster_match"]
    assert f("example-memory-recall", ["example-memory"]) is True
    assert f("mem", ["example-memory"]) is False
    assert f("EXAMPLE-MEMORY", ["example-memory"]) is True
    assert f("x", ["", None, "x"]) is True
    assert f("", ["x"]) is False and f(None, ["x"]) is False
    assert f("x", None) is False


def test_thermal_roster_excludes_embed_but_keeps_the_memory_components(ns):
    roster = ns["_thermal_memory_roster"]()
    assert "embed" not in roster
    assert set(roster) == {"example-memory", "example-memory-search", "example-memory-augment", "example-memory-index", "example-memory-chain", "example-memory-bridge"}
    ns["_conf"]["HELM_THERMAL_MEMORY_CALLERS"] = "embed"   # an operator CAN add it back explicitly
    assert "embed" in ns["_thermal_memory_roster"]()


def test_memory_critical_caller_conf_adds_never_replaces(ns):
    ns["_conf"]["HELM_THERMAL_MEMORY_CALLERS"] = "example-memory-x, example-grader-memory"
    f = ns["_is_memory_critical_caller"]
    assert f("example-memory-x-recall") is True and f("example-grader-memory") is True
    assert f("example-memory") is True          # roster still applies
    assert f("example-cabinet") is False


def test_memory_critical_caller_has_no_body_opt_out(ns):
    """A request-body never_cloud flag is honoured by _resolve_never_cloud but
    must NOT be an escape hatch here: the function takes only the identity."""
    import inspect
    assert list(inspect.signature(ns["_is_memory_critical_caller"]).parameters) == ["agent_id"]


def test_defer_decision_only_at_red_only_for_non_memory(ns):
    f = ns["_thermal_defer_decision"]
    assert f("example-cabinet", "RED") is True
    assert f("vp-tech", "RED") is True
    assert f(None, "RED") is True                  # anonymous => deferred
    assert f("example-memory", "RED") is False         # CRITICAL exception keeps fail-open
    assert f("example-memory-index-canon", "RED") is False
    for s in ("GREEN", "YELLOW", "ORANGE", "DRAINING", "UNKNOWN"):
        assert f("example-cabinet", s) is False
    ns["_conf"]["HELM_THERMAL_DEFER_ENABLED"] = "off"
    assert f("example-cabinet", "RED") is False            # kill-switch


def test_thermal_deferred_body_shape(ns):
    p = {"retry_after_ms": 90000, "thermal_state": "RED", "thermal_max_c": 96.4}
    b = ns["_thermal_deferred_body"](p)
    assert b["status"] == "deferred"
    assert {"status", "reason", "retry_after_ms", "message"} <= set(b)
    assert b["reason"] == "helm_thermal_red" and b["retry_after_ms"] == 90000
    assert b["thermal_max_c"] == 96.4
    # No retry hint in pstate => generic default (120s), never 0.
    assert ns["_thermal_deferred_body"]({})["retry_after_ms"] == 120000
    assert ns["_THERMAL_DEFER_ERROR"] == "helm_thermal_deferred"


# --------------------------------------------------------------------------
# Read-only look at the real box (no admission side effects: pure reader only)
# --------------------------------------------------------------------------

@pytest.mark.skipif(not Path("/sys/class/thermal").exists(), reason="no sysfs thermal tree")
def test_real_sysfs_zones_are_readable_and_plausible(ns):
    # Skip on the RAW sysfs listing, never on the function under test: a broken
    # _thermal_zone_files() on a box that HAS zones must fail, not skip.
    if not list(Path("/sys/class/thermal").glob("thermal_zone*/temp")):
        pytest.skip("no thermal_zone*/temp under /sys/class/thermal (container/VM runner)")
    files = ns["_thermal_zone_files"]()
    assert files, "sysfs has thermal_zone*/temp but _thermal_zone_files() returned nothing"
    r = ns["_read_thermal_zones"](files)
    assert r["max_c"] is not None and r["errors"] == {}
    assert 20.0 <= r["max_c"] <= 110.0


def test_malformed_pressure_and_defer_tunables_log_helm_conf_bad_value(ns):
    """PR #3 review FN-3 sweep: every numeric helm.conf reader is loud on a bad value."""
    ns["_conf"] = {"HELM_PRESSURE_YELLOW_QUEUE_MAX": "ten", "HELM_DEFER_DEFAULT_RETRY_AFTER_MS": "2m"}
    assert ns["_pressure_conf_num"]("HELM_PRESSURE_YELLOW_QUEUE_MAX", 10, int) == 10
    assert ns["_defer_conf"]("HELM_DEFER_DEFAULT_RETRY_AFTER_MS", int) == ns["_DEFER_DEFAULTS"]["HELM_DEFER_DEFAULT_RETRY_AFTER_MS"]
    keys = [e["key"] for e in ns["_events"] if e.get("event") == "helm_conf_bad_value"]
    assert keys == ["HELM_PRESSURE_YELLOW_QUEUE_MAX", "HELM_DEFER_DEFAULT_RETRY_AFTER_MS"]


def test_sampler_logs_effective_config_and_flags_stale_v1_overrides(ns, tmp_path):
    """HELM-178 deploy trap: a helm.conf still carrying v1 92/94/96 beats the
    code defaults. The sampler's first line makes that visible."""
    _point_zones_at(ns, _write_zones(tmp_path, [70.0]))
    ns["_conf"].update({"HELM_PRESSURE_THERMAL_RED_C": "96",
                        "HELM_PRESSURE_THERMAL_HYSTERESIS_C": "2"})
    stop = threading.Event()
    ns["_thermal_sampler_loop"](stop, sleep=lambda s: stop.set())
    ev = [e for e in ns["_events"] if e["event"] == "thermal_config"]
    assert len(ev) == 1
    assert ev[0]["entry_c"] == [87.0, 90.0, 96.0]
    assert "HELM_PRESSURE_THERMAL_RED_C" in ev[0]["overridden_keys"]
    assert ev[0]["stale_v1_hysteresis_key"] is True
    assert ev[0]["low_prio_limits"] == {"YELLOW": 1, "ORANGE": 1, "GREEN": 3}
    assert ev[0]["sample_event_enabled"] is True and ev[0]["sample_event_zones"] == ["ORANGE", "RED"]


# ==========================================================================
# Thermal zones v3 (decision 20260926): CPU%/RAM% recording in ORANGE/RED
# ==========================================================================

_STAT_A = "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3 4 5 6 7 8 9 10\n"   # busy 200 / total 1000
_STAT_B = "cpu  400 0 200 900 100 0 0 0 0 0\ncpu0 1 2 3 4 5 6 7 8 9 10\n"   # busy 600 / total 1600
_MEMINFO = "MemTotal:       131072000 kB\nMemFree:        1000 kB\nMemAvailable:    32768000 kB\n"


def _point_proc_at(ns, tmp_path, stat_text=_STAT_A, meminfo_text=_MEMINFO):
    (tmp_path / "stat").write_text(stat_text)
    (tmp_path / "meminfo").write_text(meminfo_text)
    ns["_THERMAL_PROC_STAT"] = str(tmp_path / "stat")
    ns["_THERMAL_PROC_MEMINFO"] = str(tmp_path / "meminfo")


def _sample_events(ns):
    return [e for e in ns["_events"] if e["event"] == "thermal_sample"]


def test_parse_proc_stat_and_cpu_delta(ns):
    a, b = ns["_parse_proc_stat"](_STAT_A), ns["_parse_proc_stat"](_STAT_B)
    assert a == (200, 1000) and b == (600, 1600)
    # delta busy 400 over delta total 600 -> 66.7 %
    assert ns["_cpu_pct_from_stat"](a, b) == 66.7
    assert ns["_cpu_pct_from_stat"](None, b) is None          # first tick: no delta
    assert ns["_cpu_pct_from_stat"](b, b) is None             # counters did not advance
    with pytest.raises(ValueError):
        ns["_parse_proc_stat"]("intr 1 2 3\n")


def test_parse_meminfo_uses_mem_available(ns):
    assert ns["_parse_meminfo"](_MEMINFO) == (75.0, 93.75)   # (131072000-32768000)/131072000
    with pytest.raises(ValueError):
        ns["_parse_meminfo"]("MemTotal: 10 kB\n")


@pytest.mark.parametrize("max_c,zone,expect_event", [
    (70.0, "GREEN", False), (87.0, "YELLOW", False),
    (90.0, "ORANGE", True), (95.0, "RED", True), (None, "UNKNOWN", False),
])
def test_thermal_sample_event_only_in_orange_and_red(ns, tmp_path, max_c, zone, expect_event):
    # v2.7 throttles CPU/RAM reads to 1 Hz; this test exercises the per-tick
    # (v3) mechanism, so pin the documented rollback knob. The throttle itself is
    # covered by test_telemetry_reads_throttle_to_one_hz_at_control_cadence.
    ns["_conf"]["HELM_THERMAL_TELEMETRY_INTERVAL_S"] = "0"
    _point_proc_at(ns, tmp_path)
    if max_c is None:
        _point_zones_at(ns, [tmp_path / "gone" / "temp"])
    else:
        _point_zones_at(ns, _write_zones(tmp_path, [max_c]))
    out = ns["_thermal_update"](1000.0, force=True)
    assert out["thermal_state"] == zone
    ns["_thermal_sample_tick"](out)                      # first tick: cpu_prev seeded, cpu_pct None
    (tmp_path / "stat").write_text(_STAT_B)
    ev = ns["_thermal_sample_tick"](out)
    got = _sample_events(ns)
    if not expect_event:
        # No route.jsonl event outside ORANGE/RED, but the header values are
        # still read every tick (decision 20260926 status-page badges).
        assert ev is None and got == []
        f = ns["_thermal_sample_fields"]()
        assert (f["thermal_cpu_pct"], f["thermal_ram_pct"]) == (66.7, 75.0)
        assert ns["_thermal_update"](1000.5)["thermal_ram_pct"] == 75.0
        assert ns["_thermal_metrics"]()["sample_events_total"] == 0
        return
    assert len(got) == 2 and ev == got[1]                 # harness log_line stores a copy
    assert got[0]["cpu_pct"] is None                      # no delta yet on the first ORANGE tick
    assert ev["zone"] == zone and ev["max_c"] == max_c and ev["hottest_zone"] == "thermal_zone0"
    assert (ev["cpu_pct"], ev["ram_pct"], ev["ram_used_gb"]) == (66.7, 75.0, 93.75)
    assert (ev["inflight"], ev["queued"]) == (0, 0)
    f = ns["_thermal_sample_fields"](now=2000.0)
    assert (f["thermal_cpu_pct"], f["thermal_ram_pct"], f["thermal_ram_used_gb"]) == (66.7, 75.0, 93.75)
    assert f["thermal_sample_age_s"] is not None
    # /pressure-shaped fields carry the latest values.
    p = ns["_thermal_update"](1000.5)
    assert (p["thermal_cpu_pct"], p["thermal_ram_pct"]) == (66.7, 75.0)
    m = ns["_thermal_metrics"]()
    assert m["cpu_pct"] == 66.7 and m["ram_pct"] == 75.0 and m["sample_events_total"] == 2
    assert m["sample_errors_total"] == 0
    assert ns["_THERMAL"]["sample_errors"] == 0


def test_thermal_sample_kill_switch(ns, tmp_path):
    _point_proc_at(ns, tmp_path)
    _point_zones_at(ns, _write_zones(tmp_path, [95.0]))
    ns["_conf"]["HELM_THERMAL_SAMPLE_EVENT_ENABLED"] = "false"
    out = ns["_thermal_update"](1000.0, force=True)
    assert out["thermal_state"] == "RED"
    assert ns["_thermal_sample_tick"](out) is None and _sample_events(ns) == []
    assert ns["_THERMAL"]["cpu_prev"] is None            # no /proc read at all when off
    assert ns["_thermal_sample_fields"]()["thermal_ram_pct"] is None


def test_gpu_pct_cache_is_null_until_recorded_then_ages(ns):
    assert ns["_gpu_pct_cached"](now=5.0) == (None, None)
    ns["_gpu_pct_record"]("37")
    pct, age = ns["_gpu_pct_cached"]()
    assert pct == 37 and age is not None and age < 1.0
    ns["_GPU_UTIL"]["ts"] = 100.0
    assert ns["_gpu_pct_cached"](now=112.5) == (37, 12.5)


def test_pressure_exposes_header_fields_in_green(ns, tmp_path):
    """decision 20260926 status-page header contract: gpu_pct/cpu_pct/ram_pct at top
    level of /v1/pressure in EVERY zone, null (never a fabricated 0) until known."""
    ns["_conf"]["HELM_THERMAL_TELEMETRY_INTERVAL_S"] = "0"   # v2.7: per-tick reads for this test
    _point_proc_at(ns, tmp_path)
    _point_zones_at(ns, _write_zones(tmp_path, [70.0]))
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "GREEN"
    assert (p["gpu_pct"], p["cpu_pct"], p["ram_pct"]) == (None, None, None)
    out = ns["_thermal_update"](force=True)
    ns["_thermal_sample_tick"](out)
    (tmp_path / "stat").write_text(_STAT_B)
    ns["_thermal_sample_tick"](out)
    ns["_gpu_pct_record"](42)
    p = ns["_pressure_state"]()
    assert (p["gpu_pct"], p["cpu_pct"], p["ram_pct"]) == (42, 66.7, 75.0)
    assert p["gpu_pct_age_s"] is not None and p["thermal_sample_age_s"] is not None
    assert _sample_events(ns) == []                      # GREEN: no route.jsonl event


def test_v232_sampler_tick_records_memstat_but_never_runs_relief(ns, tmp_path):
    """HELM-292 v2.32 (review FN-2): memory relief does network I/O (/api/ps, unload
    POSTs); it runs on its own thread and must never be called from the thermal tick, even
    when a _memrelief_tick is present in the namespace (as it is in the live proxy)."""
    ns["_conf"]["HELM_THERMAL_TELEMETRY_INTERVAL_S"] = "0"
    _point_proc_at(ns, tmp_path)
    _point_zones_at(ns, _write_zones(tmp_path, [95.0]))
    calls = []
    ns["_memrelief_tick"] = lambda *a, **k: calls.append(a) or "ok"
    out = ns["_thermal_update"](1000.0, force=True)
    ns["_thermal_sample_tick"](out)
    (tmp_path / "stat").write_text(_STAT_B)
    ns["_thermal_sample_tick"](out)
    assert calls == []
    assert ns["_THERMAL"]["memstat"] is not None and ns["_THERMAL"]["memstat_ts"] is not None


def test_thermal_sample_never_raises_into_sampler(ns, tmp_path):
    ns["_THERMAL_PROC_STAT"] = str(tmp_path / "missing" / "stat")
    ns["_THERMAL_PROC_MEMINFO"] = str(tmp_path / "missing" / "meminfo")
    _point_zones_at(ns, _write_zones(tmp_path, [95.0]))
    out = ns["_thermal_update"](1000.0, force=True)
    assert ns["_thermal_sample_tick"](out) is None
    assert ns["_THERMAL"]["sample_errors"] == 1
    errs = [e for e in ns["_events"] if e["event"] == "thermal_sample_error"]
    assert len(errs) == 1 and "FileNotFoundError" in errs[0]["error"]
    # The sampler loop itself keeps running past a dead recorder.
    stop = threading.Event()
    waits = []

    def fake_sleep(s):
        waits.append(s)
        if len(waits) == 2:
            stop.set()
    ns["_thermal_sampler_loop"](stop, sleep=fake_sleep)
    # v2.7: RED cadence is the 100 ms floor. A failed telemetry read never
    # stamps telemetry_last_read_ts, so every tick retries (and counts) it.
    assert waits == [0.1, 0.1] and ns["_THERMAL"]["sampler_errors"] == 0
    assert ns["_THERMAL"]["sample_errors"] == 3


def test_sampler_loop_emits_thermal_sample_each_tick_in_red(ns, tmp_path):
    ns["_conf"]["HELM_THERMAL_TELEMETRY_INTERVAL_S"] = "0"   # v2.7: per-tick reads (v3 mechanism)
    _point_proc_at(ns, tmp_path)
    _point_zones_at(ns, _write_zones(tmp_path, [95.0]))
    stop = threading.Event()
    waits = []

    def fake_sleep(s):
        waits.append(s)
        (tmp_path / "stat").write_text(_STAT_B)
        if len(waits) == 3:
            stop.set()
    ns["_thermal_sampler_loop"](stop, sleep=fake_sleep)
    got = _sample_events(ns)
    assert waits == [0.1, 0.1, 0.1] and len(got) == 3      # v2.7: RED = 100 ms floor
    assert got[0]["cpu_pct"] is None and got[1]["cpu_pct"] == 66.7 and got[2]["cpu_pct"] is None
    assert all(e["zone"] == "RED" and e["ram_pct"] == 75.0 for e in got)


# ==========================================================================
# HELM-178 review fixes (20260925)
# ==========================================================================

def test_gate_low_prio_classification_follows_configure(ns):
    """F1: the P5-P7 classification is read under the gate lock, so a
    configure() that moves low_prio_min (conf /reload) governs the NEXT
    acquire — a P5 caller is low at min 5 and not low at min 6."""
    g = _gate(ns, "YELLOW", 3, low=1)
    a = g.acquire(5, alive=lambda: False)[0]
    assert a is not None and g.snapshot()["inflight_low"] == 1
    assert g.acquire(6, alive=lambda: False)[0] is None          # sub-limit full
    g.configure("YELLOW", 3, 1, 6, 90.0)                 # P5 is no longer low
    b = g.acquire(5, alive=lambda: False)[0]
    assert b is not None and g.snapshot()["inflight_low"] == 1
    g.release(a); g.release(b)
    assert g.snapshot()["inflight"] == 0 and g.snapshot()["inflight_low"] == 0


def test_gate_invariants_under_concurrent_acquire_release_and_zone_flips(ns):
    """Concurrency: 12 threads acquire/release with random priorities and
    memory flags while the zone flips YELLOW/ORANGE/RED/UNKNOWN. At every
    admit inflight <= limit and inflight_low <= low_limit; afterwards nothing
    is leaked (no tokens, no waiters, counters reconcile) and every thread
    returned (no deadlock)."""
    import random
    g = _gate(ns, "YELLOW", 3, low=1)
    zones = [("YELLOW", 3, 1), ("ORANGE", 1, None), ("RED", 0, None), ("UNKNOWN", 1, None)]
    stop, bad, lock = threading.Event(), [], threading.Lock()
    admits, holds = [0], [0]

    def worker(seed):
        rnd = random.Random(seed)
        while not stop.is_set():
            alive = (lambda: False) if rnd.random() < 0.5 else (lambda: not stop.is_set())
            tok, _info = g.acquire(rnd.choice([1, 2, 5, 6, 7, None]), memory=rnd.random() < 0.2,
                                   alive=alive)
            if tok is None:
                with lock:
                    holds[0] += 1
                continue
            s = g.snapshot()
            # HELM-216: in RED memory owns memory_reserve_effective slots beyond limit 0.
            if s["limit"] is not None and s["inflight"] > s["limit"] + s["memory_reserve_effective"]:
                bad.append(s)
            # Memory callers are exempt from the P5-P7 sub-limit (_eligible), so a
            # low-priority MEMORY job may sit above low_limit.
            if s["low_limit"] is not None and s["inflight_low"] > s["low_limit"] + s["inflight_memory"]:
                bad.append(s)
            with lock:
                admits[0] += 1
            time.sleep(rnd.random() * 0.005)
            g.release(tok)
            g.release(tok)                                   # double release: no-op

    def flipper():
        rnd = random.Random(7)
        while not stop.is_set():
            z, lim, low = rnd.choice(zones)
            g.configure(z, lim, low, 5, 90.0)
            time.sleep(rnd.random() * 0.02)

    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(12)]
    ths.append(threading.Thread(target=flipper, daemon=True))
    for t in ths:
        t.start()
    time.sleep(1.2)
    stop.set()
    for t in ths:
        t.join(timeout=5)
    assert not [t for t in ths if t.is_alive()], "a thread never returned (deadlock)"
    assert bad == [], bad[:2]
    s = g.snapshot()
    assert s["inflight"] == 0 and s["inflight_low"] == 0 and s["queued"] == 0
    assert s["inflight_by_backend"] == {} and len(g._tokens) == 0
    assert s["acquired_total"] == admits[0] and s["client_gone_total"] == holds[0]
    assert admits[0] > 0 and holds[0] > 0


def test_pressure_exposes_gate_fault_counter(ns, tmp_path):
    """F2: the D9 gate-fault admit (fail-open by design) must reach /pressure,
    the surface callers read — not only /metrics (five-point rule #4)."""
    files = _write_zones(tmp_path, [80.0])
    _point_zones_at(ns, files)
    assert ns["_pressure_state"]()["thermal_gate_errors_total"] == 0
    real = ns["_THERMAL_GATE"]

    class _Broken:
        def acquire(self, *a, **kw):
            raise RuntimeError("boom")
        def snapshot(self):
            return real.snapshot()
        def configure(self, *a, **kw):
            return real.configure(*a, **kw)
    ns["_THERMAL_GATE"] = _Broken()
    try:
        tok, body = ns["_thermal_slot_acquire"]("example-cabinet", 3)
        assert tok is None and body is None                  # admitted, no token
        assert [e for e in ns["_events"] if e["event"] == "thermal_gate_error"]
        p = ns["_pressure_state"]()
        assert p["thermal_gate_errors_total"] == 1
        assert ns["_thermal_metrics"]()["gate_errors_total"] == 1
    finally:
        ns["_THERMAL_GATE"] = real


def test_v4_red_has_zero_dwell_leaves_on_first_sample_below_90(ns):
    """decision 20260927: RED leaves on the FIRST sample below 90 (no dwell); >= 90 holds RED."""
    t = _thresholds(ns)
    f = ns["_thermal_next_state"]
    st, since = f(90.0, "RED", None, 100.0, t)
    assert st == "RED"
    st, since = f(89.9, "RED", since, 100.0, t)
    assert st != "RED"


# --------------------------------------------------------------------------
# v2.7 (HELM-182, 20260930): dynamic cadence, 1 Hz telemetry throttle,
# dT/dt projection in SHADOW mode with hold, guard, RED incident journal,
# /thermal-history body, GPU% never a pressure input.
# --------------------------------------------------------------------------

def test_telemetry_reads_throttle_to_one_hz_at_control_cadence(ns, tmp_path):
    """Spec §8 / brief F6: control may sample at 10 Hz, CPU/RAM reads and the
    ORANGE/RED `thermal_sample` event do not. Two immediate ticks = one read."""
    _point_proc_at(ns, tmp_path)
    _point_zones_at(ns, _write_zones(tmp_path, [95.0]))
    out = ns["_thermal_update"](1000.0, force=True)
    assert out["thermal_state"] == "RED"
    assert ns["_thermal_sample_tick"](out) is not None       # first read (cpu_pct None: no delta yet)
    (tmp_path / "stat").write_text(_STAT_B)
    assert ns["_thermal_sample_tick"](out) is None           # inside the 1 s interval: skipped
    assert ns["_thermal_sample_fields"]()["thermal_cpu_pct"] is None
    assert len(_sample_events(ns)) == 1
    # Sampler loop at the RED floor: three 100 ms ticks -> still one event.
    stop = threading.Event()
    waits = []

    def fake_sleep(s):
        waits.append(s)
        if len(waits) == 3:
            stop.set()
    ns["_thermal_sampler_loop"](stop, sleep=fake_sleep)
    assert waits == [0.1, 0.1, 0.1] and len(_sample_events(ns)) == 1
    # Expiring the interval re-reads (and now has a CPU delta).
    ns["_THERMAL"]["telemetry_last_read_ts"] -= 5.0
    ev = ns["_thermal_sample_tick"](out)
    assert ev is not None and ev["cpu_pct"] == 66.7 and len(_sample_events(ns)) == 2


def test_sampler_interval_hot_bands_derive_from_entry_thresholds(ns_v3):
    """Brief F12: the 0.2 s / 0.1 s bands sit on the YELLOW / ORANGE entry
    thresholds (86 / 89 under the pinned v3 table), not on hard-coded 87 / 90."""
    f = ns_v3["_thermal_sampler_interval"]
    assert f("GREEN", max_c=85.9, inflight=0) == 0.5        # >=84 pre-YELLOW band
    assert f("YELLOW", max_c=86.0, inflight=0) == 0.2       # v3 YELLOW entry
    assert f("YELLOW", max_c=88.9, inflight=0) == 0.2
    assert f("ORANGE", max_c=89.0, inflight=0) == 0.1       # v3 ORANGE entry
    assert f("GREEN", max_c=79.9, inflight=0) == 10.0
    assert f("GREEN", max_c=80.0, inflight=0) == 5.0


def test_sampler_interval_inflight_caps_at_active_max_and_sensor_floor(ns):
    f = ns["_thermal_sampler_interval"]
    assert f("GREEN", max_c=70.0, inflight=1) == 1.0        # any HELM GPU job: <=1 s even when cold
    assert f("GREEN", max_c=70.0, inflight=0) == 10.0
    assert f("RED", max_c=95.0, inflight=3) == 0.1          # never below the floor
    ns["_conf"]["HELM_THERMAL_SENSOR_FLOOR_S"] = "0.5"
    assert f("RED", max_c=95.0, inflight=0) == 0.5          # floor clamps the hot bands
    ns["_conf"]["HELM_THERMAL_ACTIVE_MAX_S"] = "0.25"
    assert f("GREEN", max_c=70.0, inflight=1) == 0.5        # active cap never under the floor
    assert f("UNKNOWN", max_c=None, inflight=0) == 2.0


def _ramp(ns, tmp_path, series):
    """Drive _thermal_update through (mono_ts, temp_c) pairs on one zone file."""
    files = _write_zones(tmp_path, [series[0][1]])
    _point_zones_at(ns, files)
    out = None
    for ts, c in series:
        files[0].write_text(f"{round(c * 1000)}\n")
        out = ns["_thermal_update"](ts, force=True)
    return out


_RISING = [(1000.0, 84.0), (1001.0, 84.5), (1002.0, 85.0), (1003.0, 85.5), (1004.0, 86.0)]  # +0.5 C/s


def test_predict_shadow_mode_exposes_promotion_but_gate_follows_observed(ns, tmp_path):
    """Brief F3 / Phase 1: default SHADOW. 86.0 C rising 0.5 C/s projects 88.5 C in
    5 s (>= YELLOW 87): control_state YELLOW, observed GREEN, gate GREEN (limit 4)."""
    out = _ramp(ns, tmp_path, _RISING)
    assert out["thermal_state"] == "GREEN" and out["thermal_predicted_state"] == "YELLOW"
    assert out["thermal_control_state"] == "YELLOW" and out["thermal_predict_mode"] == "shadow"
    assert out["thermal_rate_c_per_s"] == 0.5 and out["thermal_projected_c"] == 88.5
    assert out["thermal_time_to_yellow_s"] == 2.0 and out["thermal_time_to_red_s"] == 13.0
    assert out["thermal_gate_state"] == "GREEN" and out["thermal_global_limit"] == 4
    assert ns["_THERMAL_GATE"].snapshot()["limit"] == 4
    assert ns["_THERMAL"]["predictive_active"] is True
    pred = [e for e in ns["_events"] if e["event"].startswith("thermal_predictive_")]
    assert [e["event"] for e in pred] == ["thermal_predictive_enter"]     # transition-only, not per tick
    assert pred[0]["control_state"] == "YELLOW" and pred[0]["thermal_state"] == "GREEN"
    # /v1/pressure publishes the same split and does not promote the fold.
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "GREEN" and p["thermal_control_state"] == "YELLOW"
    assert p["thermal_gate_state"] == "GREEN" and p["state"] == "GREEN"


def test_predict_enforce_mode_drives_new_admission_gate(ns, tmp_path):
    """Phase 2 switch (conf + /reload, no restart): the same ramp lowers the
    box-wide limit to YELLOW's 3 while the observed state is still GREEN."""
    ns["_conf"]["HELM_THERMAL_PREDICT_MODE"] = "enforce"
    out = _ramp(ns, tmp_path, _RISING)
    assert out["thermal_state"] == "GREEN" and out["thermal_control_state"] == "YELLOW"
    assert out["thermal_gate_state"] == "YELLOW" and out["thermal_global_limit"] == 3
    assert ns["_THERMAL_GATE"].snapshot()["limit"] == 3
    # Any other value reads as shadow (the safe direction).
    ns["_conf"]["HELM_THERMAL_PREDICT_MODE"] = "ENFORCE_PLEASE"
    assert ns["_thermal_predict_mode"]() == "shadow"
    ns["_conf"]["HELM_THERMAL_PREDICT_MODE"] = "Enforce"
    assert ns["_thermal_predict_mode"]() == "enforce"


def test_predict_kill_switch_and_min_points(ns, tmp_path):
    ns["_conf"]["HELM_THERMAL_PREDICT_ENABLED"] = "false"
    out = _ramp(ns, tmp_path, _RISING)
    assert out["thermal_rate_c_per_s"] == 0.5                 # still measured ...
    assert out["thermal_predicted_state"] == "GREEN" and out["thermal_control_state"] == "GREEN"
    assert out["thermal_projected_c"] == 86.0                 # ... but never projected
    # Two points cannot promote (RATE_MIN_POINTS default 3).
    ns2 = _load_namespace()
    (tmp_path / "b").mkdir()
    out2 = _ramp(ns2, tmp_path / "b", [(1000.0, 84.0), (1001.5, 86.0)])
    assert out2["thermal_rate_c_per_s"] > 1.0 and out2["thermal_control_state"] == "GREEN"


def test_predict_hold_latches_promotion_and_delays_demotion(ns, tmp_path):
    """Brief F3: a noisy slope must not flap the gate at sampler cadence. After a
    promotion the control state stays up for PREDICT_HOLD_S (3 s) even when the
    projection drops at once; the observed state is untouched throughout."""
    ns["_conf"]["HELM_THERMAL_RATE_WINDOW_S"] = "1"            # short window: slope reacts fast
    series = [(1000.0, 85.0), (1000.5, 85.5), (1001.0, 86.0)]  # +1 C/s over 1 s -> projects 91 (ORANGE)
    out = _ramp(ns, tmp_path, series)
    assert out["thermal_state"] == "GREEN" and out["thermal_control_state"] == "ORANGE"
    files = ns["_thermal_zone_files"]()
    files[0].write_text("86000\n")                             # flat from here: raw projection = GREEN
    # Projection first falls at 1002.0 (promotion was 1001.0). Demotion needs BOTH
    # >= hold since the promotion AND >= hold since the fall: 1005.0, not before.
    for ts in (1002.0, 1002.5, 1003.0, 1003.5, 1004.0, 1004.9):
        out = ns["_thermal_update"](ts, force=True)
        assert out["thermal_rate_c_per_s"] == 0.0 or ts < 1003.0
        assert out["thermal_control_state"] == "ORANGE", ts     # held
        assert out["thermal_state"] == "GREEN"
    out = ns["_thermal_update"](1005.0, force=True)            # 3 s after the projection first fell
    assert out["thermal_control_state"] == "GREEN"
    events = [e["event"] for e in ns["_events"] if e["event"].startswith("thermal_predictive_")]
    assert events == ["thermal_predictive_enter", "thermal_predictive_exit"]
    # Never a 10 Hz log stream: 10 updates, 2 predictive lines, 0 thermal_transition.
    assert not [e for e in ns["_events"] if e["event"] == "thermal_transition"]


def test_predict_hold_never_delays_an_observed_demotion(ns, tmp_path):
    """review 20260930 (FIX-NOW): the predictive hold applies ONLY to a
    predictive promotion. When the OBSERVED state falls (RED -> ORANGE on the first
    fresh read < 90 C, the v4 ruling RED dwell 0), control_state and -- in enforce mode --
    the admission gate must follow at once. Holding RED for PREDICT_HOLD_S would be
    a 3 s RED dwell by the back door, and in shadow mode it logs a false
    thermal_predictive_enter that pollutes the Phase 2 evidence."""
    for mode in ("enforce", "shadow"):
        n = _load_namespace()
        n["_conf"]["HELM_THERMAL_PREDICT_MODE"] = mode
        d = tmp_path / mode
        d.mkdir()
        files = _write_zones(d, [93.0])
        _point_zones_at(n, files)
        for ts in (1000.0, 1000.5, 1001.0, 1001.5):                 # flat RED, no slope
            out = n["_thermal_update"](ts, force=True)
        assert out["thermal_state"] == "RED" and out["thermal_control_state"] == "RED"
        files[0].write_text("89500\n")                             # first fresh read < 90 C
        out = n["_thermal_update"](1002.0, force=True)
        assert out["thermal_state"] == "ORANGE", mode
        assert out["thermal_control_state"] == "ORANGE", mode       # not held at RED
        if mode == "enforce":
            assert out["thermal_gate_state"] == "ORANGE" and out["thermal_global_limit"] == 1
        assert not [e for e in n["_events"] if e["event"].startswith("thermal_predictive_")], mode


def test_malformed_gpu_observe_busy_pct_never_raises_from_pressure_state(ns, tmp_path):
    """review 20260930 (FIX-NOW): v2.7 added GPU_OBSERVE_BUSY_PCT reads to
    _pressure_state(), which dispatch() calls. A conf typo must fall back loudly to
    the default (95) via _pressure_conf_num, never raise on the admission path."""
    _point_zones_at(ns, _write_zones(tmp_path, [60.0]))
    ns["_gpu_pct_record"](97)
    ns["_conf"]["GPU_OBSERVE_BUSY_PCT"] = "95%"
    p = ns["_pressure_state"]()
    assert p["gpu_busy"] is True and p["state"] == "GREEN"
    assert p["gpu_work_unattributed"] is True                    # inflight 0, gpu 97 >= 95
    out = ns["_thermal_update"](1000.0, force=True)
    row = ns["_thermal_history_record"](out, now=1000.0)
    assert row is not None and row["gpu_work_unattributed"] is True


def test_history_record_errors_are_counted_and_log_throttled(ns, tmp_path):
    """review 20260930 (five-point rule #5 + log flood): a persistently failing
    history/incident path runs at up to 10 Hz. It must be COUNTED (visible on
    /metrics) and its log line throttled, not 36,000 route.jsonl lines an hour."""
    def boom(*a, **k):
        raise RuntimeError("synthetic")
    ns["_thermal_incident_tick"] = boom
    _point_zones_at(ns, _write_zones(tmp_path, [60.0]))
    out = ns["_thermal_update"](1000.0, force=True)
    for i in range(50):
        assert ns["_thermal_history_record"](out, now=1000.0 + i * 0.1) is None
    assert ns["_THERMAL"]["history_errors"] == 50
    errs = [e for e in ns["_events"] if e["event"] == "thermal_history_error"]
    assert len(errs) == 1 and "RuntimeError" in errs[0]["error"]
    assert ns["_thermal_metrics"]()["history_errors_total"] == 50


def test_predict_guard_counts_errors_and_publishes_observed_state(ns, tmp_path):
    """Brief F3b: an exception inside the projection must not turn the update
    UNKNOWN (box-wide limit 1). Observed state is published, error counted + logged."""
    def boom(*a, **k):
        raise ZeroDivisionError("synthetic")
    ns["_thermal_rate_projection_unguarded"] = boom
    _point_zones_at(ns, _write_zones(tmp_path, [88.0]))
    out = ns["_thermal_update"](1000.0, force=True)
    assert out["thermal_state"] == "YELLOW" and out["thermal_control_state"] == "YELLOW"
    assert out["thermal_gate_state"] == "YELLOW" and out["thermal_global_limit"] == 3
    assert out["thermal_rate_c_per_s"] == 0.0 and out["thermal_projected_c"] == 88.0
    assert ns["_THERMAL"]["predict_errors"] == 1 and ns["_THERMAL"]["read_failures"] == 0
    errs = [e for e in ns["_events"] if e["event"] == "thermal_predict_error"]
    assert len(errs) == 1 and "ZeroDivisionError" in errs[0]["error"]
    m = ns["_thermal_metrics"]()                                # counted where Prometheus can see it
    assert m["predict_errors_total"] == 1 and m["control_state"] == "YELLOW" and m["control_severity"] == 1
    p = ns["_pressure_state"]()
    assert p["thermal_state"] == "YELLOW" and p["state"] == "YELLOW"


def _hist_row(ns, ts, state, temp_c, now):
    out = {"thermal_max_c": temp_c, "thermal_state": state, "thermal_control_state": state,
           "thermal_predicted_state": state, "thermal_projected_c": temp_c, "thermal_rate_c_per_s": 0.0}
    return ns["_thermal_history_record"](out, now=now)


def test_red_incident_journal_is_le_one_hz_and_pre_window_seeds_once(ns, tmp_path):
    """Brief F5 + F6: the crash journal appends at <=1 Hz while the 10 Hz samples
    stay in memory and all land in the final JSON; the pre-window list is built
    only on the tick that STARTS the incident."""
    inc_dir = tmp_path / "inc"
    ns["_conf"].update({"HELM_THERMAL_INCIDENT_DIR": str(inc_dir),
                        "HELM_THERMAL_INCIDENT_PRE_S": "5", "HELM_THERMAL_INCIDENT_POST_S": "2"})
    seen = []
    real_tick = ns["_thermal_incident_tick"]

    def spy(row, history_rows, t):
        seen.append(len(history_rows) if history_rows else 0)
        return real_tick(row, history_rows, t)
    ns["_thermal_incident_tick"] = spy
    for i in range(10):                                        # 990..999 GREEN at 1 Hz
        _hist_row(ns, None, "GREEN", 80.0, 990.0 + i)
    assert seen == [0] * 10 and not inc_dir.exists()           # nothing durable before RED
    for i in range(11):                                        # 1000.0..1001.0 RED at 10 Hz
        _hist_row(ns, None, "RED", 93.0 + i * 0.1, 1000.0 + i * 0.1)
    # The STARTING tick hands over the ring (11 rows: 10 GREEN + first RED); every
    # later RED tick passes an empty tuple (F5: no per-tick full-history copy).
    assert seen[10] == 11 and seen[11:] == [0] * 10
    active = list(inc_dir.glob("thermal-incident-*.active.jsonl"))
    assert len(active) == 1
    lines = [json.loads(x) for x in active[0].read_text().splitlines()]
    assert [x["kind"] for x in lines] == ["incident_start", "sample"]   # 1 Hz: only the 1001.0 row
    assert len(lines[0]["pre_and_first_red_samples"]) == 6
    assert all("mono" not in s for s in lines[0]["pre_and_first_red_samples"])
    start_ev = [e for e in ns["_events"] if e["event"] == "thermal_red_incident_start"]
    assert len(start_ev) == 1 and start_ev[0]["journal"] == str(active[0])
    # Post-window: cooling rows until close_after (1001.0 + 2 s).
    _hist_row(ns, None, "ORANGE", 89.0, 1002.0)
    _hist_row(ns, None, "YELLOW", 86.0, 1003.0)                # >= close_after -> finalize
    assert not list(inc_dir.glob("*.active.jsonl"))            # journal superseded
    js = list(inc_dir.glob("thermal-incident-*.json"))
    md = list(inc_dir.glob("thermal-incident-*.md"))
    assert len(js) == 1 and len(md) == 1
    payload = json.loads(js[0].read_text())
    assert payload["summary"]["sample_count"] == 6 + 10 + 2    # every in-memory sample, full rate
    assert payload["summary"]["red_samples"] == 11 and payload["summary"]["peak_c"] == 94.0
    assert payload["summary"]["thresholds_c"] == {"yellow": 87.0, "orange": 90.0, "red": 92.5}
    assert all("mono" not in s for s in payload["samples"])
    assert ns["_THERMAL_INCIDENT"]["active"] is False and ns["_THERMAL_INCIDENT"]["samples"] == []
    assert "Thermal thresholds unchanged: YELLOW 87.0" in md[0].read_text()


def test_red_incident_overlapping_episodes_merge(ns, tmp_path):
    ns["_conf"].update({"HELM_THERMAL_INCIDENT_DIR": str(tmp_path / "inc"),
                        "HELM_THERMAL_INCIDENT_PRE_S": "1", "HELM_THERMAL_INCIDENT_POST_S": "3"})
    _hist_row(ns, None, "RED", 93.0, 1000.0)
    _hist_row(ns, None, "ORANGE", 89.5, 1001.0)
    _hist_row(ns, None, "RED", 93.5, 1002.0)                   # inside the post-window: extends it
    _hist_row(ns, None, "ORANGE", 89.0, 1004.0)
    assert ns["_THERMAL_INCIDENT"]["active"] is True           # close moved to 1005.0
    _hist_row(ns, None, "YELLOW", 86.0, 1005.0)
    assert ns["_THERMAL_INCIDENT"]["active"] is False
    js = list((tmp_path / "inc").glob("thermal-incident-*.json"))
    assert len(js) == 1
    s = json.loads(js[0].read_text())["summary"]
    assert s["red_samples"] == 2 and s["peak_c"] == 93.5 and s["sample_count"] == 5
    assert len([e for e in ns["_events"] if e["event"] == "thermal_red_incident_saved"]) == 1


def test_thermal_history_body_windows_and_downsamples(ns, monkeypatch):
    hist = ns["_THERMAL"]["telemetry_history"]
    now = time.monotonic()
    for i in range(1000):                                      # 100 s at 10 Hz
        hist.append({"mono": now - 100.0 + i * 0.1, "ts": "t", "temp_c": 80.0 + i * 0.01,
                     "state": "GREEN", "control_state": "GREEN", "predicted_state": "GREEN",
                     "inflight": 0, "queued": 0, "limit": 4, "gpu_pct": None})
    body = ns["_thermal_history_body"](window_s=50, max_points=20)
    pts = body["points"]
    assert 10 <= len(pts) <= 21 and pts[-1]["temp_c"] == hist[-1]["temp_c"]   # newest point always kept
    assert all(p["age_s"] <= 50.5 for p in pts) and pts[0]["age_s"] > pts[-1]["age_s"]
    assert body["thresholds_c"] == {"yellow": 87.0, "orange": 90.0, "red": 92.5}
    assert body["sample_floor_s"] == 0.1 and body["incident_active"] is False
    assert body["predictive_enabled"] is True and body["predictive_active"] is False
    assert body["latest"] == pts[-1]
    assert set(pts[0]) >= {"age_s", "ts", "temp_c", "gpu_pct", "cpu_pct", "ram_pct", "state",
                           "control_state", "predicted_state", "projected_c", "rate_c_per_s",
                           "inflight", "queued", "limit"}
    # Bounds are clamped, never trusted from the query string.
    big = ns["_thermal_history_body"](window_s=99999, max_points=99999)
    assert big["window_s"] == 600 and len(big["points"]) == 1000
    assert ns["_thermal_history_body"](window_s=1, max_points=1)["window_s"] == 5
    # A promoted latest row reports predictive_active.
    hist[-1]["control_state"] = "YELLOW"
    assert ns["_thermal_history_body"](window_s=10, max_points=10)["predictive_active"] is True


def test_gpu_utilization_never_promotes_pressure(ns, tmp_path):
    """the operator decision 1 (20260930): an instant GPU > 95 % is /pressure information
    only. It must not promote ORANGE through ollama_state, however it is read."""
    # The HELM-65 Ollama bands live in _pressure_state's local table; use the defaults.
    d = ns["_PRESSURE_DEFAULTS"]
    t = {"ol_yellow_r": float(d["HELM_PRESSURE_OLLAMA_YELLOW_RATE"]),
         "ol_orange_r": float(d["HELM_PRESSURE_OLLAMA_ORANGE_RATE"]),
         "ol_red_r": float(d["HELM_PRESSURE_OLLAMA_RED_RATE"])}
    green = {"ollama_5xx_rate_5m": 0.0, "ollama_total_5m": 10, "ollama_5xx_5m": 0, "ollama_503_recent": False}
    assert ns["_ollama_pressure_state"](green, True, t) == "GREEN"      # gpu_blocked_now ignored
    assert ns["_ollama_pressure_state"](green, False, t) == "GREEN"
    red = dict(green, ollama_503_recent=True)
    assert ns["_ollama_pressure_state"](red, False, t) == "RED"         # backend failures still count
    _point_zones_at(ns, _write_zones(tmp_path, [70.0]))
    ns["_gpu_blocked"] = lambda: (True, "gpu 99% >= 95")
    ns["_gpu_pct_record"](99)
    p = ns["_pressure_state"]()
    assert p["gpu_blocked"] is True and p["gpu_busy"] is True and p["gpu_pct"] == 99
    assert p["gpu_work_unattributed"] is True                  # busy with zero HELM jobs: flagged, not acted on
    assert p["ollama_state"] == "GREEN" and p["state"] == "GREEN" and p["thermal_state"] == "GREEN"


def test_gate_memory_reserve_applies_only_in_red_green_has_no_reserve(ns):
    """decision 20261008 (HELM-216): memory reserve applies ONLY in RED zone.
    In GREEN, YELLOW, ORANGE: reserve is 0 and memory competes for shared slots.
    This test verifies that in GREEN with limit 4 and reserve 1:
    - All 4 non-memory jobs are admitted (no reserve held back).
    - The effective reserve is 0 (not 1)."""
    g = ns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1)
    
    # Verify effective reserve is 0 in GREEN
    snap = g.snapshot()
    assert snap["memory_reserve"] == 1, "Configured reserve should be 1"
    assert snap["memory_reserve_effective"] == 0, "Effective reserve should be 0 in GREEN"
    
    # Acquire 4 non-memory jobs - all should succeed
    toks = [g.acquire(3)[0] for _ in range(4)]
    assert all(toks), "All 4 non-memory jobs should be admitted in GREEN"
    assert g.snapshot()["inflight"] == 4
    
    # The 5th non-memory job should wait (limit is 4)
    tok5, info = g.acquire(3, alive=lambda: False)   # acquire() ignores timeout (HELM-195c); a hung-up waiter is dropped
    assert tok5 is None, "5th job should not be admitted (limit=4)"
    
    # Release all
    for tok in toks:
        g.release(tok)
    assert g.snapshot()["inflight"] == 0


def test_gate_memory_reserve_applies_only_in_red_red_has_reserve(ns):
    """decision 20261008 (HELM-216): in RED with limit 0 and reserve 1:
    - 1 memory job is admitted (uses the reserve slot).
    - 0 non-memory jobs are admitted.
    - The effective reserve is 1 (not 0)."""
    g = ns["ThermalGate"]()
    g.configure("RED", 0, None, 5, 95.0, memory_reserve=1)
    
    # Verify effective reserve is 1 in RED
    snap = g.snapshot()
    assert snap["memory_reserve"] == 1, "Configured reserve should be 1"
    assert snap["memory_reserve_effective"] == 1, "Effective reserve should be 1 in RED"
    
    # Acquire 1 memory job - should succeed
    tok_mem = g.acquire(2, memory=True)[0]
    assert tok_mem is not None, "Memory job should be admitted in RED using reserve"
    assert g.snapshot()["inflight"] == 1 and g.snapshot()["inflight_memory"] == 1
    
    # Try to acquire non-memory job - should wait (limit is 0, reserve is full)
    tok_app, info = g.acquire(3, alive=lambda: False)   # acquire() ignores timeout (HELM-195c); a hung-up waiter is dropped
    assert tok_app is None, "Non-memory job should not be admitted (limit=0, reserve taken)"
    
    # Release memory job
    g.release(tok_mem)
    assert g.snapshot()["inflight"] == 0


def test_gate_memory_reserve_applies_only_in_red_orange_has_no_reserve(ns):
    """decision 20261008 (HELM-216): in ORANGE with limit 2 and reserve 1:
    - 2 non-memory jobs are admitted (no reserve held back).
    - The effective reserve is 0 (not 1)."""
    g = ns["ThermalGate"]()
    g.configure("ORANGE", 2, None, 5, 90.0, memory_reserve=1)
    
    # Verify effective reserve is 0 in ORANGE
    snap = g.snapshot()
    assert snap["memory_reserve"] == 1, "Configured reserve should be 1"
    assert snap["memory_reserve_effective"] == 0, "Effective reserve should be 0 in ORANGE"
    
    # Acquire 2 non-memory jobs - both should succeed
    toks = [g.acquire(3)[0] for _ in range(2)]
    assert all(toks), "Both non-memory jobs should be admitted in ORANGE"
    assert g.snapshot()["inflight"] == 2
    
    # The 3rd job should wait (limit is 2)
    tok3, info = g.acquire(3, alive=lambda: False)   # acquire() ignores timeout (HELM-195c); a hung-up waiter is dropped
    assert tok3 is None, "3rd job should not be admitted (limit=2)"
    
    # Release all
    for tok in toks:
        g.release(tok)
    assert g.snapshot()["inflight"] == 0


# --------------------------------------------------------------------------
# R2 S-8: GREEN P5-P7 sub-limit on the main instance (operator ruling A / review F-2)
# --------------------------------------------------------------------------

def test_green_low_limit_caps_p5_at_three_and_admits_p2(ns):
    t = _thresholds(ns)
    limit, low = ns["_thermal_limits_for"]("GREEN", t, True)
    g = _gate(ns, "GREEN", limit, low=low)
    held = [g.acquire(5, alive=lambda: False)[0] for _ in range(3)]
    assert all(held)
    assert g.acquire(5, alive=lambda: False)[0] is None            # 4th P5 waits with a slot free
    assert g.acquire(2, alive=lambda: False)[0] is not None        # a P2 still gets the 4th slot


def test_green_low_limit_does_not_touch_pool_scopes(ns):
    g = ns["ThermalGate"]()
    g.configure("GREEN", 4, 3, 5, 80.0, backend_limits={"tiny": (6, None)})
    toks = [g.acquire(5, backend="tiny", alive=lambda: False)[0] for _ in range(6)]
    assert all(toks)                                               # tiny keeps its own 6/6 with no low limit


def test_green_low_limit_empty_is_today(ns, monkeypatch):
    ns["_conf"]["HELM_THERMAL_GREEN_LOW_PRIO_LIMIT"] = ""
    assert ns["_thermal_limits_for"]("GREEN", _thresholds(ns), True) == (4, None)       # kill switch
    ns["_conf"]["HELM_THERMAL_GREEN_LOW_PRIO_LIMIT"] = "9"
    assert ns["_thermal_limits_for"]("GREEN", _thresholds(ns), True) == (4, None)       # >= limit: no-op
    ns["_conf"]["HELM_THERMAL_GREEN_LOW_PRIO_LIMIT"] = "-2"
    assert ns["_thermal_limits_for"]("GREEN", _thresholds(ns), True) == (4, 3)          # bad value -> default
