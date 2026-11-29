"""HELM-217 part 3 seed test (written first, HELM-220 step 4).

Since HELM-195c, ThermalGate.acquire() and WaitingRoom.admit() IGNORE `timeout`; the only way
out of the queue without admission is the caller hanging up (`alive()` returns False, checked
before the first wait). Nine tests in test_helm_thermal_pressure.py still relied on the old
bounded wait and failed (3) or hung (6) at cbaeba9. This file pins the rewrite:
  - none of the nine passes `timeout=` to acquire()/admit()/_thermal_slot_acquire, except the
    one test whose point is that a timeout is ignored;
  - none expects the removed 503 THERMAL_HOLD / HELM_THERMAL_HOLD_TIMEOUT behaviour;
  - the test harness extracts _client_gone_body and _CLIENT_GONE_ERROR (CLIENT_GONE shape);
  - each keeps at least its old number of assert statements (rewritten, not hollowed out);
  - each of the nine passes on its own within 30 s (no hangs).
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
TT = HERE / "test_helm_thermal_pressure.py"

IGNORED_TIMEOUT_TEST = "test_slot_acquire_timeout_is_ignored_hang_up_is_the_only_exit"
# name -> minimum number of assert statements (old count at cbaeba9, minus asserts that only timed the old wait)
NINE = {
    "test_admit_enforces_thermal_ceiling_and_releases_when_cleared": 6,
    "test_gate_box_wide_limit_counts_across_models_and_paths": 5,
    "test_gate_yellow_low_priority_sublimit": 8,
    "test_gate_blocked_low_waiter_does_not_block_higher_waiter": 3,
    "test_slot_acquire_red_waiter_that_hangs_up_gets_client_gone_shape": 7,   # was ..._timeout_shape_is_503_thermal_hold
    IGNORED_TIMEOUT_TEST: 3,                                                  # was ..._memory_callers_get_the_shorter_bound
    "test_slot_acquire_second_backend_shares_the_same_limit": 3,
    "test_gate_low_prio_classification_follows_configure": 4,
    "test_gate_invariants_under_concurrent_acquire_release_and_zone_flips": 6,
}
RETIRED = ["test_slot_acquire_timeout_shape_is_503_thermal_hold",
           "test_slot_acquire_memory_callers_get_the_shorter_bound"]


def _tree():
    return ast.parse(TT.read_text(encoding="utf-8"))


def _funcs():
    return {n.name: n for n in _tree().body if isinstance(n, ast.FunctionDef)}


def _gate_calls(fn):
    """Calls to .acquire(...), .admit(...) or ns["_thermal_slot_acquire"](...)."""
    out = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("acquire", "admit"):
            out.append(node)
        elif (isinstance(f, ast.Subscript) and isinstance(f.slice, ast.Constant)
              and f.slice.value == "_thermal_slot_acquire"):
            out.append(node)
    return out


def test_the_nine_exist_and_the_retired_names_are_gone():
    f = _funcs()
    for name in NINE:
        assert name in f, name
    for name in RETIRED:
        assert name not in f, name


@pytest.mark.parametrize("name", [n for n in NINE if n != IGNORED_TIMEOUT_TEST])
def test_no_timeout_keyword_on_gate_calls(name):
    fn = _funcs()[name]
    bad = [c.lineno for c in _gate_calls(fn) if "timeout" in {k.arg for k in c.keywords}]
    assert bad == [], f"{name}: timeout= still passed at lines {bad}"


def test_the_ignored_timeout_test_really_passes_a_timeout():
    fn = _funcs()[IGNORED_TIMEOUT_TEST]
    assert any("timeout" in {k.arg for k in c.keywords} for c in _gate_calls(fn))


@pytest.mark.parametrize("name", list(NINE))
def test_no_removed_behaviour_is_expected(name):
    fn = _funcs()[name]
    consts = {n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert "THERMAL_HOLD" not in consts
    assert not any(c.startswith("HELM_THERMAL_HOLD_TIMEOUT") for c in consts)


@pytest.mark.parametrize("name,minimum", list(NINE.items()))
def test_assertions_were_rewritten_not_removed(name, minimum):
    fn = _funcs()[name]
    n = sum(isinstance(x, ast.Assert) for x in ast.walk(fn))
    assert n >= minimum, f"{name}: {n} asserts, expected at least {minimum}"


def test_harness_extracts_the_client_gone_helpers():
    wanted = {}
    for node in _tree().body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("_WANTED_FUNCS", "_WANTED_CONSTS"):
            wanted[node.targets[0].id] = ast.literal_eval(node.value)
    assert "_client_gone_body" in wanted["_WANTED_FUNCS"]
    assert "_CLIENT_GONE_ERROR" in wanted["_WANTED_CONSTS"]


@pytest.mark.parametrize("name", list(NINE))
def test_each_of_the_nine_passes_without_hanging(name):
    try:
        p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"{TT}::{name}"],
                           cwd=str(HERE.parent), capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{name} hung for 30 s (still waiting on a timeout HELM-195c ignores?)")
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-1000:]
