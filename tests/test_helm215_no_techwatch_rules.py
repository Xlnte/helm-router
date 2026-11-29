"""HELM-215 (decision 20261009): HELM schedules EVERY caller by heat zone + priority only.

Example-Crawler-Legacy/Example-Crawler callers must go through the same gate, priority ordering and
WaitingRoom as everyone else. Same safety harness as test_helm_thermal_pressure.py:
the proxy module is never imported; pieces are extracted with ast and exec'd.

Run:  timeout 60 python3 -m pytest tests/test_helm215_no_techwatch_rules.py -q
"""
import ast
import collections
import itertools
import os
import threading
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(os.environ.get("HELM_THERMAL_SRC", ROOT / "helm-proxy-v2.py"))
# HELM-263 (v3.2): the real file is untracked; assert the tracked template AND the live file when present.
PRIORITIES = ROOT / "config" / "helm-priorities.yaml.example"
_LIVE_PRIORITIES = Path(__import__("lib.config_paths", fromlist=["resolve"]).resolve("HELM_PRIORITIES", "helm-priorities.yaml"))
_FUNCS = {"_resolve_priority", "_priority_registration", "_prio_num"}
_CLASSES = {"WaitingRoom"}
_REMOVED = ("_is_techwatch_caller", "_tw_admission_enabled", "_tw_early_admission_check",
            "_tw_deferred_body", "_tw_log_admission", "_tw_conf", "_tw_429_headers",
            "_TW_DEFER_ERROR", "_TW_ADMISSION_DEFAULTS", "helm_techwatch_deferred",
            "helm_techwatch_admission")


@pytest.fixture(scope="module")
def tree():
    return ast.parse(SRC.read_text())


@pytest.fixture(params=["example"] + (["live"] if _LIVE_PRIORITIES.exists() else []))
def ns(tree, request):
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in _FUNCS)
            or (isinstance(n, ast.ClassDef) and n.name in _CLASSES)]
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    if request.param == "live" and "example-crawler-legacy-stage-b" not in str(
            yaml.safe_load(_LIVE_PRIORITIES.read_text())):
        pytest.skip("live priorities carry deployment-specific caller ids, not the example ids")
    space = {"os": os, "time": time, "threading": threading, "itertools": itertools,
             "_collections": collections, "collections": collections,
             "log_line": lambda ev: None, "_conf": {},
             "_priorities": yaml.safe_load((PRIORITIES if request.param == "example" else _LIVE_PRIORITIES).read_text())}
    exec(compile(mod, str(SRC), "exec"), space)  # noqa: S102 -- harness precedent
    return space


def test_no_crawler_special_case_symbols_remain(tree):
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    for sym in _REMOVED:
        assert sym not in names, sym
        assert not any(sym in s for s in strings), sym


def test_dispatch_and_gate_have_no_caller_name_branches(tree):
    """dispatch / WaitingRoom / thermal gate never branch on a example-crawler/example-crawler-legacy caller name."""
    for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name in ("dispatch", "_thermal_slot_acquire", "_dispatch_with_fallback")] + \
              [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "WaitingRoom"]:
        for c in ast.walk(fn):
            if isinstance(c, ast.Constant) and isinstance(c.value, str):
                low = c.value.lower()
                assert "example-crawler-legacy" not in low and "example-crawler" not in low, (fn.name, c.value)


def test_crawler_stageb_resolves_like_any_registered_p5_caller(ns):
    pri = ns["_resolve_priority"]
    assert pri("example-crawler-legacy-stage-b", None) == 5
    assert pri("example-crawler-legacy-stage-a", None) == 5           # substring entry, generic
    assert pri("example-bi", None) == 5              # another P5 caller
    # explicit request priority beats the registration for everyone alike
    assert pri("example-crawler-legacy-stage-b", 3) == 3 and pri("example-bi", 3) == 3
    # unregistered callers get the same default path
    assert pri("nobody-registered", None) == ns["_priorities"]["_default"]


def _admit_in_thread(wr, order, label, priority, started):
    def run():
        started.set()
        assert wr.admit("m", priority, timeout=20) is True
        order.append(label)
    th = threading.Thread(target=run)
    th.start()
    return th


def test_crawler_p5_is_ordered_in_waiting_room_exactly_like_other_p5(ns):
    """Cap 1, slot held. Queue: P5(other) , P5(example-crawler-legacy), P3. Release one at a time =>
    P3 first, then the two P5 in arrival order -- the caller name changes nothing."""
    wr = ns["WaitingRoom"](cap=1, admit_timeout=30.0)
    pri = ns["_resolve_priority"]
    assert wr.admit("m", pri("holder", 1), timeout=5) is True       # take the only slot
    order, threads = [], []
    for label, agent, explicit in (("other-p5", "example-bi", None),
                                   ("example-crawler-legacy-p5", "example-crawler-legacy-stage-b", None),
                                   ("p3", "someone", 3)):
        ev = threading.Event()
        threads.append(_admit_in_thread(wr, order, label, pri(agent, explicit), ev))
        ev.wait(2)
        time.sleep(0.25)                                            # fix arrival order
    expect = ["p3", "other-p5", "example-crawler-legacy-p5"]
    for i, want in enumerate(expect):
        wr.release("m")
        deadline = time.monotonic() + 5
        while len(order) <= i and time.monotonic() < deadline:
            time.sleep(0.05)
        assert order[i] == want, order
    for th in threads:
        th.join(timeout=5)
    assert order == expect


def test_crawler_p5_admitted_immediately_when_slot_free(ns):
    wr = ns["WaitingRoom"](cap=2, admit_timeout=30.0)
    pri = ns["_resolve_priority"]
    t0 = time.monotonic()
    assert wr.admit("m", pri("example-crawler-legacy-stage-b", None), timeout=5) is True
    assert wr.admit("m", pri("example-bi", None), timeout=5) is True
    assert time.monotonic() - t0 < 1.0


def test_obsolete_conf_keys_are_listed_and_logged_once():
    src = SRC.read_text()
    assert "_warn_obsolete_conf_keys(_conf)" in src
    t = ast.parse(src)
    fn = next(n for n in t.body if isinstance(n, ast.FunctionDef) and n.name == "_warn_obsolete_conf_keys")
    consts = next(n for n in t.body if isinstance(n, ast.Assign)
                  and any(getattr(x, "id", "") == "_OBSOLETE_TW_CONF_KEYS" for x in n.targets))
    events = []
    space = {"log_line": lambda ev: events.append(ev), "_obsolete_tw_logged": False}
    mod = ast.Module(body=[consts, fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, "x", "exec"), space)  # noqa: S102
    space["_warn_obsolete_conf_keys"]({"HELM_TECHWATCH_CALLERS": "x", "HELM_TECHWATCH_NEW": "y", "OTHER": "z"})
    space["_warn_obsolete_conf_keys"]({"HELM_TECHWATCH_CALLERS": "x"})
    assert len(events) == 1 and events[0]["event"] == "helm_conf_obsolete_keys"
    assert events[0]["keys"] == ["HELM_TECHWATCH_CALLERS", "HELM_TECHWATCH_NEW"]
    events.clear()
    space["_obsolete_tw_logged"] = False
    space["_warn_obsolete_conf_keys"]({"OTHER": "z"})
    assert events == []
