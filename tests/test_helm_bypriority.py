#!/usr/bin/env python3
"""Unit/smoke tests — GET /requests-by-priority (candidate 20260719-bypriority).

Verifies the exact JSON contract the operator dashboard is being built against:

  { ts, window_s, pressure{state,running,max_concurrency,gpu_blocked,queue_depth},
    inflight[{priority,agent_id,app_id,model,tier,elapsed_ms}],
    waiting[{priority,agent_id,app_id,model,waited_ms}],
    by_priority{Pn: {inflight,waiting,recent,models,avg_latency_ms,status_mix}},
    recent[{ts,priority,agent_id,app_id,model,tier,status,latency_ms}] }

SAFETY (same harness pattern as test_helm_stage1.py): the proxy module is NEVER
imported. The live-view functions + module-level state are extracted from the
candidate source with `ast` and exec'd in an isolated namespace with stubbed
_pressure_state/_resolve_priority and a temp LOG_PATH — no port bind, no network,
no config reads. Safe next to the live service.

Run:   python3 test_helm_bypriority.py        (standalone runner)
  or:  pytest test_helm_bypriority.py
Env:   HELM_BYPRIORITY_SRC=/path/to/proxy.py overrides the source searched.
"""
import ast
import collections
import itertools
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_SEARCH = [
    os.environ.get("HELM_BYPRIORITY_SRC") or "",
    str(Path(__file__).resolve().parents[1] / "helm-proxy-v2.py"),  # the repo copy (20260928 F1)
    # INFRA-464 (20261019): <old-home> candidates archived; repo copy only.
]

_WANTED_FUNCS = {
    "_priority_label", "_live_track_start", "_live_track_admitted",
    "_live_track_done", "_tail_route_events", "_live_status_bucket",
    "_requests_by_priority_body", "_prio_num", "_bump",
}
_WANTED_CONSTS = {
    "_LIVE_LOCK", "_LIVE_SEQ", "_LIVE_REQUESTS", "_LIVE_RECENT",
    "_LIVE_EVENT_TYPES", "_LIVE_PRIORITIES",
}

# Stub census priority map: example-crawler -> P3, advisory agents -> P2, default P6.
_STUB_PRI = {"example-crawler": 3, "cabinet": 2}


def _load_ns(log_path):
    src_path = next((Path(p) for p in _SEARCH if p and Path(p).exists()), None)
    assert src_path is not None, f"no proxy source found in {_SEARCH!r}"
    tree = ast.parse(src_path.read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got_funcs = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    missing = _WANTED_FUNCS - got_funcs
    assert not missing, f"candidate source missing live-view funcs: {missing}"

    ns = {
        # stdlib the extracted code touches
        "threading": threading, "itertools": itertools,
        "_collections": collections, "json": json, "os": os, "time": time,
        "datetime": datetime, "timezone": timezone,
        # module globals stubbed for isolation
        "LOG_PATH": log_path,
        "_pressure_state": lambda: {
            "state": "GREEN", "queue_depth": 0, "running": 1,
            "max_concurrency": 6, "gpu_blocked": False,
            "estimated_wait_ms": 0, "timeout_rate_5m": 0.0,
        },
        "_resolve_priority": lambda aid, explicit: (
            explicit if explicit is not None and str(explicit).strip() != ""
            else _STUB_PRI.get((aid or "").lower(), 6)),
    }
    mod = ast.Module(body=keep, type_ignores=[])
    exec(compile(mod, str(src_path), "exec"), ns)
    return ns


def _iso(dt):
    return dt.isoformat()


def _mk_log(path, now):
    """Synthetic route.jsonl: 3 in-window events + 1 out-of-window + 1 non-route."""
    rows = [
        # P2 explicit, 200
        {"event": "route", "task_id": "t1", "agent_id": "example-platform-cabinet",
         "app_id": "FORGE", "priority": 2, "tier": "LOCAL_MID",
         "model": "huihui-e2b-16k", "status": 200, "latency_ms": 1200,
         "ts": _iso(now - timedelta(seconds=5))},
        # legacy event, NO priority field -> must derive via map (example-crawler -> P3), 5xx
        {"event": "legacy_route", "task_id": None, "agent_id": "example-crawler",
         "app_id": None, "tier": "LOCAL_MID", "model": "huihui-e2b-16k",
         "status": 503, "latency_ms": 400,
         "ts": _iso(now - timedelta(seconds=10))},
        # unknown agent, no priority -> default P6, 200
        {"event": "route", "task_id": "t2", "agent_id": "mystery",
         "app_id": None, "priority": None, "tier": "LOCAL_HEAVY",
         "model": "qwen3.6-35b", "status": 200, "latency_ms": 3000,
         "ts": _iso(now - timedelta(seconds=20))},
        # OUT of 60s window -> excluded
        {"event": "route", "task_id": "t-old", "agent_id": "example-platform-cabinet",
         "app_id": "FORGE", "priority": 2, "tier": "LOCAL_MID",
         "model": "huihui-e2b-16k", "status": 200, "latency_ms": 999,
         "ts": _iso(now - timedelta(seconds=300))},
        # non-route event type -> ignored
        {"event": "helm_pressure", "state": "GREEN",
         "ts": _iso(now - timedelta(seconds=1))},
    ]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return rows


def _build(ns):
    return ns["_requests_by_priority_body"](60)


# ------------------------------- tests ---------------------------------------

def test_top_level_contract_shape():
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "route.jsonl")
        _mk_log(lp, datetime.now(timezone.utc))
        ns = _load_ns(lp)
        body = _build(ns)
    # items_by_priority added 20260719-alpha2 (additive; all prior keys intact)
    assert set(body) == {"ts", "window_s", "pressure", "inflight", "waiting",
                         "by_priority", "recent", "items_by_priority"}, set(body)
    assert body["window_s"] == 60
    datetime.fromisoformat(body["ts"])  # parseable iso8601
    # decision 20260926: /api/requests-by-priority pressure surface widened to mirror
    # /v1/pressure for the top-nav live badges (gpu_pct/cpu_pct/ram_pct +
    # thermal_state/thermal_max_c). Original keys remain.
    assert set(body["pressure"]) == {
        "state", "running", "max_concurrency", "gpu_blocked", "queue_depth",
        "thermal_state", "thermal_max_c",
        "gpu_pct", "gpu_pct_age_s", "cpu_pct", "ram_pct",
    }
    assert body["pressure"]["state"] == "GREEN"
    assert body["pressure"]["max_concurrency"] == 6
    assert body["pressure"]["gpu_blocked"] is False
    # Stub _pressure_state in this test does not emit thermal/utilization
    # fields; the contract is that they're PRESENT (rendered as "–" in the UI
    # when None), not that they have a value here.
    assert body["pressure"]["gpu_pct"] is None
    assert body["pressure"]["cpu_pct"] is None
    assert body["pressure"]["ram_pct"] is None
    json.dumps(body)  # fully JSON-serializable


def test_recent_window_filter_order_and_fields():
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "route.jsonl")
        _mk_log(lp, datetime.now(timezone.utc))
        ns = _load_ns(lp)
        body = _build(ns)
    rec = body["recent"]
    assert len(rec) == 3, rec                       # old + non-route excluded
    assert [r["agent_id"] for r in rec] == ["example-platform-cabinet", "example-crawler", "mystery"]  # newest first
    for r in rec:
        assert set(r) == {"ts", "priority", "agent_id", "app_id", "model",
                          "tier", "status", "latency_ms"}, set(r)
    assert rec[0]["priority"] == "P2"   # explicit int 2 normalized
    assert rec[1]["priority"] == "P3"   # derived from priority map (no field in event)
    assert rec[2]["priority"] == "P6"   # default


def test_by_priority_aggregation():
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "route.jsonl")
        _mk_log(lp, datetime.now(timezone.utc))
        ns = _load_ns(lp)
        body = _build(ns)
    bp = body["by_priority"]
    assert set(bp) == {"P2", "P3", "P6"}            # only priorities with activity
    assert list(bp) == ["P2", "P3", "P6"]           # emitted in P1..P7 order
    for b in bp.values():
        assert set(b) == {"inflight", "waiting", "recent", "models",
                          "avg_latency_ms", "status_mix"}, set(b)
    assert bp["P2"] == {"inflight": 0, "waiting": 0, "recent": 1,
                        "models": {"huihui-e2b-16k": 1}, "avg_latency_ms": 1200,
                        "status_mix": {"200": 1}}
    assert bp["P3"]["status_mix"] == {"5xx": 1}     # 503 buckets as 5xx
    assert bp["P3"]["avg_latency_ms"] == 400
    assert bp["P6"]["models"] == {"qwen3.6-35b": 1}


def test_live_registry_lifecycle_and_inflight_waiting_lists():
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "route.jsonl")  # empty log
        Path(lp).touch()
        ns = _load_ns(lp)
        # request 1: advisory agents P2, admitted (inflight)
        r1 = ns["_live_track_start"]({"agent_id": "cabinet", "app_id": "FORGE",
                                      "priority": 2}, "qwen3.6-35b",
                                     {"key": "LOCAL_HEAVY"})
        ns["_live_track_admitted"](r1)
        # request 2: example-crawler, no explicit priority (map -> P3), still waiting
        r2 = ns["_live_track_start"]({"agent_id": "example-crawler"}, "huihui-e2b-16k",
                                     {"key": "LOCAL_MID"})
        body = _build(ns)
        inf, wai = body["inflight"], body["waiting"]
        assert len(inf) == 1 and len(wai) == 1
        assert set(inf[0]) == {"priority", "agent_id", "app_id", "model",
                               "tier", "elapsed_ms"}
        assert inf[0]["priority"] == "P2" and inf[0]["tier"] == "LOCAL_HEAVY"
        assert isinstance(inf[0]["elapsed_ms"], int) and inf[0]["elapsed_ms"] >= 0
        assert set(wai[0]) == {"priority", "agent_id", "app_id", "model", "waited_ms"}
        assert wai[0]["priority"] == "P3" and wai[0]["app_id"] is None
        bp = body["by_priority"]
        assert bp["P2"]["inflight"] == 1 and bp["P3"]["waiting"] == 1
        # done -> removed from live view
        ns["_live_track_done"](r1)
        ns["_live_track_done"](r2)
        body2 = _build(ns)
        assert body2["inflight"] == [] and body2["waiting"] == []
        # done is idempotent / None-safe (mirrors best-effort contract)
        ns["_live_track_done"](r1)
        ns["_live_track_done"](None)


def test_ring_and_file_dedupe():
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "route.jsonl")
        rows = _mk_log(lp, now)
        ns = _load_ns(lp)
        # same event present in the in-memory ring AND the file -> counted once
        ns["_LIVE_RECENT"].append(dict(rows[0]))
        # ring-only event (e.g. file rotated away) -> still counted
        ns["_LIVE_RECENT"].append({
            "event": "route", "task_id": "t-ring", "agent_id": "cabinet",
            "app_id": None, "priority": 2, "tier": "LOCAL_HEAVY",
            "model": "qwen3.6-35b", "status": 200, "latency_ms": 800,
            "ts": _iso(now - timedelta(seconds=2))})
        body = _build(ns)
    assert len(body["recent"]) == 4, body["recent"]     # 3 file + 1 ring-only
    assert body["by_priority"]["P2"]["recent"] == 2      # t1 deduped, t-ring added


def test_status_bucket_and_priority_label_helpers():
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "route.jsonl")
        Path(lp).touch()
        ns = _load_ns(lp)
    sb = ns["_live_status_bucket"]
    assert sb(200) == "200" and sb(429) == "429" and sb(404) == "404"
    assert sb(500) == "5xx" and sb(503) == "5xx" and sb(None) == "unknown"
    pl = ns["_priority_label"]
    assert pl(1) == "P1" and pl("P4") == "P4" and pl("p2") == "P2" and pl("3") == "P3"
    assert pl(None, "example-crawler") == "P3"      # census map
    assert pl(None, "nobody") == "P6"        # default
    assert pl("garbage") == "P6" and pl(99) == "P6"


def test_missing_log_file_degrades_gracefully():
    ns = _load_ns("/nonexistent/route.jsonl")
    body = _build(ns)
    assert body["recent"] == [] and body["by_priority"] == {}
    assert body["pressure"]["state"] == "GREEN"


def _main():
    tests = [(k, v) for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {name}: {e}")
        except Exception as e:
            failed += 1
            print(f"ERROR {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
