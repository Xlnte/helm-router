"""HELM-114 tests: benchmark isolation mode (TRAFFIC | TESTING | OFF).

Design: <operator-home>/.claude/plans/more-helm-work-fuzzy-naur-agent-a382387452e4c61ee.md (v2)


SAFETY (same harness pattern as test_helm_thermal_pressure.py / test_helm73):
the proxy module is NEVER imported. The isolation block, the thermal roster
helpers it reuses, the HELM-73 check it hooks, the /callers view and
_dispatch_with_fallback are extracted from the repo source with `ast` and
exec'd in an isolated namespace — no port bind, no network, no config reads,
no side effects. The state file is a tmp_path file; every network / subprocess
/ WaitingRoom entry point is replaced by a stub that RAISES, so any refusal
path that reaches I/O fails loudly here (design 2.8 / 11.2a).

THE HIGHEST-PRIORITY PROPERTY IN THIS FILE (design 2.2a): OFF is a total
platform hard-stop including the memory system. Every defensive, unknown,
malformed, expired or exception path MUST resolve to TRAFFIC. The tests named
test_failsafe_* pin that direction; they are the ones a reviewer greps for.

Run:  python3 -m pytest /srv/helm/tests/test_helm114_isolation.py -q
"""
import ast
import collections
import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path as _P464

sys.path.insert(0, str(_P464(__file__).resolve().parents[1]))
from lib import config_paths as _config_paths  # noqa: E402  INFRA-464
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helm_thermal_pressure as _thermal  # reuse its extraction sets (path inserted above)
from _proxy_paths import add_proxy_paths  # noqa: E402

_SRC = Path(os.environ.get("HELM114_SRC") or
            (Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"))

_WANTED_FUNCS = set(_thermal._WANTED_FUNCS) | {
    # ST-004 d0: dispatch()/_dispatch_with_fallback call these around admit()
    "_wr_wait_reset", "_wr_wait_record", "_wr_wait_fields",
    # HELM-114 block
    "_isolation_model_key",   # 20260930: ':latest' tag normalisation
    "_isolation_idle_state", "_isolation_conf", "_isolation_bool", "_isolation_enabled",
    "_isolation_log_throttled", "_isolation_base_mode", "_isolation_log_fields",
    "_isolation_mode", "_isolation_extra_exempt", "_isolation_exempt", "_isolation_decision",
    "_isolation_expires_in_s", "_isolation_deferred_body", "_isolation_refusal_headers",
    "_isolation_admit", "_isolation_h73_restart_suppressed", "_isolation_note_contamination",
    "_isolation_pid_alive", "_isolation_pid_descends_from", "_isolation_parse_compute_apps",
    "_isolation_sample", "_isolation_persist_locked", "_isolation_restore_on_start",
    "_isolation_run_record_locked", "_isolation_helm_version", "_isolation_finish_locked",
    "_isolation_after_finish", "_isolation_alert_text", "_isolation_alert", "_alertlib_ensure_path",
    "_isolation_alert_async", "_isolation_activate", "_isolation_deactivate",
    "_isolation_body", "_isolation_loop_active", "_isolation_loop_tick",
    # HELM-175 / HELM-177 (e): declared GPU tenants recorded, not counted as contamination
    "_isolation_known_gpu_tenants", "_isolation_known_tenant_match",
    "_embed_apply_keep_alive", "_memory_roster_effective", "_memory_roster_fallback", "_conf_csv", "_pinned_local_tokens_n",
    # metrics + callers
    "_bump", "_bump_bounded", "_record_metric", "_metrics_snapshot", "_metrics_prometheus",
    "_callers_registered_names", "_callers_is_registered", "_callers_body",
    "_scan_route_events", "_alpha2_cache_get", "_alpha2_cache_put", "_priority_label",
    "_resolve_priority",
    # HELM-73 hook
    "_h73_cfg", "_h73_bool", "_h73_read_max_loaded_models", "_h73_over_cap",
    "_h73_loaded_models", "_h73_failure_count", "_h73_capture_nvidia_smi",
    "_h73_append_incident", "_h73_restart_ollama", "_h73_verify_recovery",
    "_h73_check_once", "_h73_status", "_record_ollama_outcome",
    # fallback chain (HELM-99 terminal property) + conf parser
    "_dispatch_with_fallback", "_parse_kv_conf", "_strip_inline_comment",
}
_WANTED_CONSTS = set(_thermal._WANTED_CONSTS) | {
    "_ISOLATION_MODE_NORMAL", "_ISOLATION_MODES", "_ISOLATION_ERROR", "_ISOLATION_OFF_ERROR",
    "_ISOLATION_ALWAYS_EXEMPT", "_ISOLATION_STATE_PATH", "_ISOLATION_CONTAMINATION_KINDS",
    "_ISOLATION_DEFAULTS", "_ISOLATION_BY_AGENT_MAX", "_ISOLATION_LOCK", "_ISOLATION_LOG_LOCK",
    "_ISOLATION_LOG_THROTTLE", "_ISOLATION_LOG_THROTTLE_S", "_ISOLATION_FAULTS",
    "_ISOLATION_LAST_RUN", "_ISOLATION", "_MEMORY_ROSTER_FALLBACK", "_MEMORY_ROSTER_FALLBACK_OOB_LOGGED", "_PINNED_LOCAL_TOKENS_DEFAULT",
    "_METRICS", "_metrics_lock", "_RECENT", "_METRICS_BY_AGENT_MAX",
    "_TOKEN_ESTIMATE",  # HELM-250: _metrics_prometheus exports token_estimator_fallback_total
    "_ALPHA2_CACHE", "_ALPHA2_CACHE_LOCK", "_ALPHA2_CACHE_TTL_S", "_ALPHA2_CACHE_MAX_KEYS",
    "_LIVE_EVENT_TYPES", "_LIVE_PRIORITIES",
    "_OLLAMA_OUTCOMES", "_OLLAMA_OUTCOMES_LOCK", "_OLLAMA_5XX_WINDOW_SECS",
    "_H73_STATE", "_H73_STATE_LOCK", "_H73_ENV_RE",
}

FULL_ROSTER = ["example-memory", "example-memory-search", "example-memory-augment", "example-memory-index", "example-memory-chain", "example-memory-bridge", "embed"]


class _Raises:
    """Any attribute access / call raises: proves a code path did NO I/O."""
    def __init__(self, what):
        self.what = what

    def __getattr__(self, name):
        raise AssertionError(f"{self.what}.{name} was touched on a refusal path")

    def __call__(self, *a, **k):
        raise AssertionError(f"{self.what} was called on a refusal path")


class _FakeAlertlib:
    """Stands in for the optional alertlib module in tests. The REAL module sends Telegram to
    PRESI and writes spool/state files — the first run of this suite did exactly
    that (2026-09-05, recorded in the runbook). Never let it be imported here."""
    def __init__(self):
        self.calls = []

    def fire(self, key, text, cooldown_sec, source="", **kw):
        self.calls.append(("fire", key, cooldown_sec, source, kw.get("severity")))
        return True

    def resolve(self, key, text=None, **kw):
        self.calls.append(("resolve", key))
        return True


# SAFETY LAYER 1 (review round 1, FIX-NOW 1): installed at MODULE IMPORT, so it
# outlives every fixture teardown. A per-test monkeypatch alone had a race — the
# proxy alerts from a daemon thread, and a thread still in flight when the test
# returned would re-import the REAL alertlib with real creds after teardown: the
# exact 2026-09-05 incident path. These two lines close it for the whole process.
os.environ["ALERTLIB_DRY_RUN"] = "1"
sys.modules["alertlib"] = _FakeAlertlib()


def _load(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM"):
            monkeypatch.delenv(k, raising=False)
    # SAFETY LAYER 2: a fresh fake per test (call recording), on top of layer 1.
    monkeypatch.setenv("ALERTLIB_DRY_RUN", "1")
    fake_alertlib = _FakeAlertlib()
    monkeypatch.setitem(sys.modules, "alertlib", fake_alertlib)
    state_path = tmp_path / "helm-isolation.json"
    monkeypatch.setenv("HELM_ISOLATION_STATE", str(state_path))
    tree = ast.parse(_SRC.read_text())
    keep = []
    for node in tree.body:
        if ((isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS)
                or (isinstance(node, ast.ClassDef) and node.name in _thermal._WANTED_CLASSES)):
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    missing = (_WANTED_FUNCS | _thermal._WANTED_CLASSES) - got
    assert not missing, f"missing from {_SRC}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events = []
    sent = []
    ns = {
        "__name__": "helm114_test_ns", "__file__": str(_SRC),
        "os": os, "time": time, "threading": threading, "itertools": itertools, "json": json,
        "re": re, "sys": sys, "subprocess": subprocess, "urllib": urllib,
        "datetime": datetime, "timezone": timezone, "Path": Path,
        "_collections": collections,
        "secrets": __import__("secrets"),
        "_conf": {}, "_apps": {},
        # INFRA-464: _isolation_body() reports config_dir / config_legacy_paths
        "_config_paths": _config_paths,
        "_priorities": {"never_cloud": list(FULL_ROSTER),
                        # ST-004 D2: the sync emits memory_roster; never_cloud is no longer the roster
                        "memory_roster": [k for k in FULL_ROSTER if k != "embed"]},
        "log_line": lambda ev: events.append(dict(ev)),
        "_gpu_blocked": lambda: (False, ""),
        "forced_model": None,                       # persist takes the json fallback path
        "_tg_send_presi": lambda text: sent.append(text) or True,
        "LOG_PATH": str(tmp_path / "route.jsonl"),
        # I/O that a refusal must NEVER touch:
        "_WAITING_ROOM": _Raises("_WAITING_ROOM"),
        "_thermal_update": _Raises("_thermal_update"),
        "_live_track_start": _Raises("_live_track_start"),
        # _dispatch_with_fallback stubs (only the isolation-terminal property is under test)
        "_tier_modality_of": lambda spec: spec.get("modality", "local"),
        "budget_gates_tier": lambda *a: (False, None),
        "_run_spend": {}, "_prices": {},
        "_is_cc_enqueue_receipt": lambda s, r: False,
        "_cc_caller_wants_async": lambda p: False,
        "_PAID_MODALITY": "paid",
        "_extract_usage": lambda *a: {},
        "estimate_paid_cost_usd": lambda *a: 0.0,
        "_run_spend_add": lambda *a: 0.0,
        "identify": lambda b, f: {"agent_id": f},
        "_provider_class": lambda p, m: "local",
        "_is_free_cap_exhausted": lambda *a: False,
    }
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent (test_helm73)
    ns["_events"] = events
    ns["_sent"] = sent
    ns["_alertlib"] = fake_alertlib
    ns["_state_path"] = state_path
    # SAFETY LAYER 3: no daemon threads in tests at all — alert synchronously, so
    # nothing can outlive the test that started it (and no sleep-polling needed).
    ns["_isolation_alert_async"] = lambda phase, st: ns["_isolation_alert"](phase, dict(st))
    # _pressure_state needs a real WaitingRoom; the refusal tests swap in _Raises.
    ns["_real_wr"] = ns["WaitingRoom"](cap=4, admit_timeout=180.0)
    return ns


@pytest.fixture
def ns(tmp_path, monkeypatch):
    return _load(tmp_path, monkeypatch)


def _ev(ns, name):
    return [e for e in ns["_events"] if e.get("event") == name]


def _activate(ns, mode="TESTING", **kw):
    kw.setdefault("owner", "test")
    kw.setdefault("run_id", "bench-test")
    st, body = ns["_isolation_activate"](mode, **kw)
    assert st == 200, body
    return body["token"]


# ==========================================================================
# FAIL-SAFE INVERSION (2.2a) — the highest-priority tests in the suite
# ==========================================================================

def test_failsafe_idle_mode_is_traffic_not_off(ns):
    assert ns["_ISOLATION"]["mode"] is None          # idle sentinel is None, never "OFF"
    assert ns["_ISOLATION_MODE_NORMAL"] == "TRAFFIC"
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert ns["_isolation_decision"]("example-grader-embed") is False


@pytest.mark.parametrize("value", ["TESTNG", "TESTING  # bench", "", "   ", "off", "OFF",
                                   "Off # x", "1", "true", "None", "TRAFFIC\t# c"])
def test_failsafe_bad_or_off_conf_value_is_traffic(ns, value):
    ns["_conf"]["HELM_BENCHMARK_MODE"] = value
    m = ns["_isolation_mode"]()
    # An inline comment is stripped (so "TESTING  # bench" is TESTING), a typo,
    # blank, or conf OFF is TRAFFIC. NEVER "OFF".
    if value.split("#", 1)[0].strip().upper() in ("TESTING", "TRAFFIC"):
        assert m == value.split("#", 1)[0].strip().upper()
    else:
        assert m == "TRAFFIC"
    assert m != "OFF"
    if value.split("#", 1)[0].strip().upper() in ("OFF", "TESTNG", "1", "TRUE", "NONE"):
        rej = _ev(ns, "helm_isolation_mode_rejected")
        assert rej and rej[-1]["effective"] == "TRAFFIC"


def test_failsafe_env_typo_is_traffic(ns, monkeypatch):
    monkeypatch.setenv("HELM_BENCHMARK_MODE", "OFF")
    assert ns["_isolation_mode"]() == "TRAFFIC"
    monkeypatch.setenv("HELM_BENCHMARK_MODE", "TESTING")
    assert ns["_isolation_mode"]() == "TESTING"


def test_failsafe_exception_inside_mode_yields_traffic_logs_and_counts(ns):
    def boom():
        raise RuntimeError("simulated conf explosion")
    ns["_isolation_base_mode"] = boom
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert ns["_ISOLATION_FAULTS"]["mode_errors"] == 1
    errs = _ev(ns, "helm_isolation_mode_error")
    assert errs and "RuntimeError: simulated conf explosion" in errs[0]["error"]
    assert errs[0]["effective"] == "TRAFFIC"


def test_failsafe_exception_inside_admit_admits_and_counts(ns):
    _activate(ns, "OFF", ttl_s=60)
    def boom(*a, **k):
        raise RuntimeError("counter table on fire")
    ns["_isolation_deferred_body"] = boom
    assert ns["_isolation_admit"]("example-grader-embed") is None       # admitted, not refused
    assert ns["_ISOLATION_FAULTS"]["admit_errors"] == 1
    assert "RuntimeError" in _ev(ns, "helm_isolation_admit_error")[0]["error"]


def test_failsafe_expiry_reverts_to_base_mode_never_off(ns):
    tok = _activate(ns, "OFF", ttl_s=60)
    assert ns["_isolation_mode"]() == "OFF"
    with ns["_ISOLATION_LOCK"]:
        ns["_ISOLATION"]["deadline_mono"] = time.monotonic() - 1
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert ns["_ISOLATION"]["mode"] is None
    exp = _ev(ns, "helm_isolation_expired")
    assert len(exp) == 1 and exp[0]["token"] == tok
    assert not ns["_state_path"].exists()                        # state file removed
    # A second read must not log a second expiry.
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert len(_ev(ns, "helm_isolation_expired")) == 1
    # The run record was emitted for ingest with the expiry stamped.
    run = _ev(ns, "helm_isolation_run")
    assert run and run[0]["expired_before_end"] is True and run[0]["isolation_verified"] is False


def test_failsafe_expiry_with_base_testing_reverts_to_testing_not_off(ns):
    ns["_conf"]["HELM_BENCHMARK_MODE"] = "TESTING"
    _activate(ns, "OFF", ttl_s=60)
    with ns["_ISOLATION_LOCK"]:
        ns["_ISOLATION"]["deadline_mono"] = time.monotonic() - 1
    assert ns["_isolation_mode"]() == "TESTING"


def test_failsafe_master_kill_switch_is_traffic_even_with_active_override(ns):
    _activate(ns, "OFF", ttl_s=60)
    ns["_conf"]["HELM_ISOLATION_ENABLED"] = "false"
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert ns["_isolation_admit"]("example-memory") is None
    assert ns["_isolation_activate"]("OFF", ttl_s=10)[0] == 503  # activate refused while disabled


def test_failsafe_restore_malformed_state_file_is_traffic(ns):
    ns["_state_path"].write_text('{"mode": "OFF"')               # truncated JSON
    assert ns["_isolation_restore_on_start"]() is None
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert not ns["_state_path"].exists()
    ns["_state_path"].write_text(json.dumps({"mode": "OFF", "deadline_wall": time.time() + 99}))
    assert ns["_isolation_restore_on_start"]() is None          # no token => discarded
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert _ev(ns, "helm_isolation_state_discarded")


def test_failsafe_restore_expired_state_is_traffic(ns):
    ns["_state_path"].write_text(json.dumps({"mode": "OFF", "token": "isol-x", "run_id": "r",
                                             "deadline_wall": time.time() - 5, "ttl_s": 60}))
    assert ns["_isolation_restore_on_start"]() is None
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert _ev(ns, "helm_isolation_expired_on_start")[0]["token"] == "isol-x"
    assert not ns["_state_path"].exists()


def test_source_has_no_off_default(ns):
    """Reviewer instruction 2.2a, mechanised: no `return "OFF"` and no
    `"mode": "OFF"` default anywhere in the isolation block."""
    src = _SRC.read_text()
    block = src[src.index("HELM-114: benchmark isolation mode"):src.index("end HELM-114")]
    code = "\n".join(ln for ln in block.splitlines() if not ln.strip().startswith("#"))
    assert 'return "OFF"' not in code
    # No ASSIGNMENT of "OFF" anywhere (a comparison `== "OFF"` is fine and expected).
    assert not re.search(r'(?<![=!<>])=\s*"OFF"', code), re.search(r'.*(?<![=!<>])=\s*"OFF".*', code).group(0)
    # The only '"mode": "OFF"' allowed is the informational echo on a 400 body.
    for ln in code.splitlines():
        if '"mode": "OFF"' in ln:
            assert '"error"' in ln and "400" in ln, ln
    assert '_ISOLATION_MODE_NORMAL = "TRAFFIC"' in code
    assert code.count('return _ISOLATION_MODE_NORMAL') >= 4        # the defensive returns


# ==========================================================================
# State machine
# ==========================================================================

def test_activate_testing_defaults_and_readback(ns):
    st, body = ns["_isolation_activate"]("TESTING", owner="helm-bench:bench-0042", owner_pid=os.getpid(),
                                         bench_key="full-v4", run_id="bench-0042",
                                         models_declared=["a:1"], resident=[{"name": "nomic-embed-text:latest",
                                                                             "expires_at": "x"}])
    assert st == 200 and body["token"].startswith("isol-") and body["mode"] == "TESTING"
    assert body["ttl_s"] == 21600 and body["ttl_clamped"] is False
    assert body["resident_at_activation"] == ["nomic-embed-text:latest"]
    assert ns["_isolation_mode"]() == "TESTING"
    ob = ns["_isolation_body"]()
    assert ob["mode"] == "TESTING" and ob["token"] == body["token"] and ob["run_id"] == "bench-0042"
    assert ob["override_active"] is True and ob["owner_alive"] is True
    assert ob["forwarding"] == "on"
    assert ob["exempt_roster_size"] == 6 and ob["memory_roster_degraded"] is False
    assert "helm-bench" in ob["exempt_roster"] and "embed" not in ob["exempt_roster"]
    assert ns["_state_path"].exists()
    ev = _ev(ns, "helm_isolation_activated")
    assert ev and ev[0]["run_id"] == "bench-0042" and ev[0]["models_declared"] == ["a:1"]


def test_activate_while_held_is_409_same_token_rearms(ns):
    tok = _activate(ns, ttl_s=100)
    st, body = ns["_isolation_activate"]("TESTING", owner="other", run_id="x")
    assert st == 409 and body["error"] == "isolation_held" and body["run_id"] == "bench-test"
    st, body = ns["_isolation_activate"]("TESTING", ttl_s=500, token=tok, models_declared=["m2"])
    assert st == 200 and body["rearmed"] is True and body["token"] == tok
    assert ns["_ISOLATION"]["rearms"] == 1 and ns["_ISOLATION"]["ttl_s"] == 500
    assert "m2" in ns["_ISOLATION"]["models_declared"]
    assert _ev(ns, "helm_isolation_rearmed")
    # Re-arm with a different MODE is refused.
    assert ns["_isolation_activate"]("OFF", ttl_s=60, token=tok)[0] == 409


def test_deactivate_wrong_token_403_right_token_200_idempotent(ns):
    tok = _activate(ns)
    assert ns["_isolation_deactivate"]("isol-wrong")[0] == 403
    assert ns["_isolation_deactivate"](None)[0] == 403
    st, body = ns["_isolation_deactivate"](tok, extra={"exit_code": 0, "wall_seconds": 12})
    assert st == 200 and body["was_active"] is True and body["run"]["exit_code"] == 0
    assert body["run"]["isolation_verified"] is True
    assert ns["_isolation_mode"]() == "TRAFFIC" and not ns["_state_path"].exists()
    st, body = ns["_isolation_deactivate"](tok)
    assert st == 200 and body["was_active"] is False               # harness finally never fails
    assert _ev(ns, "helm_isolation_deactivated") and _ev(ns, "helm_isolation_run")


def test_stale_clear_requires_dead_owner_pid(ns):
    _activate(ns, owner_pid=os.getpid())
    assert ns["_isolation_deactivate"](stale=True)[1]["error"] == "owner_alive"
    ns["_isolation_deactivate"](ns["_ISOLATION"]["token"])
    _activate(ns)                                                   # no owner_pid
    assert ns["_isolation_deactivate"](stale=True)[1]["error"] == "no_owner_pid"
    ns["_isolation_deactivate"](ns["_ISOLATION"]["token"])
    # A pid that cannot exist => dead => cleared, and LOGGED, never silent.
    _activate(ns, owner_pid=2 ** 22 - 1)
    if ns["_isolation_pid_alive"](2 ** 22 - 1):
        pytest.skip("pid 4194303 happens to exist on this box")
    st, body = ns["_isolation_deactivate"](stale=True, reason="stale")
    assert st == 200 and body["finished"] == "stale_cleared"
    assert _ev(ns, "helm_isolation_stale_cleared")
    assert ns["_isolation_mode"]() == "TRAFFIC"


def test_ttl_testing_clamped_off_rejected(ns):
    st, body = ns["_isolation_activate"]("TESTING", ttl_s=10 ** 9)
    assert st == 200 and body["ttl_s"] == 86400 and body["ttl_clamped"] is True
    assert _ev(ns, "helm_isolation_ttl_clamped")
    ns["_isolation_deactivate"](body["token"])
    assert ns["_isolation_activate"]("OFF")[1]["error"] == "ttl_required"
    st, body = ns["_isolation_activate"]("OFF", ttl_s=14400)
    assert st == 400 and body["error"] == "ttl_exceeds_max" and body["max_ttl_s"] == 900
    assert ns["_isolation_activate"]("OFF", ttl_s=0)[1]["error"] == "ttl_invalid"
    assert ns["_isolation_activate"]("OFF", ttl_s="abc")[1]["error"] == "ttl_invalid"
    assert ns["_isolation_activate"]("BOGUS", ttl_s=10)[1]["error"] == "invalid_mode"
    assert ns["_isolation_mode"]() == "TRAFFIC"                     # nothing leaked into effect


def test_alert_safety_layers_are_installed():
    """FIX-NOW 1: the fake must be process-wide (import time), not fixture-scoped."""
    assert isinstance(sys.modules.get("alertlib"), _FakeAlertlib)
    assert os.environ.get("ALERTLIB_DRY_RUN") == "1"


def test_off_activation_alerts_entry_and_exit(ns):
    tok = _activate(ns, "OFF", ttl_s=120)
    entry = _ev(ns, "helm_isolation_alert")                         # synchronous in tests (layer 3)
    assert entry and entry[0]["phase"] == "entry" and entry[0]["sent_via"] == "alertlib"
    ns["_isolation_deactivate"](tok)
    assert _ev(ns, "helm_isolation_alert")[-1]["phase"] == "exit"
    calls = ns["_alertlib"].calls
    assert calls[0][:2] == ("fire", "helm-isolation-off") and calls[0][2] == 300   # never cooldown 0
    assert calls[0][4] == "HIGH"
    assert calls[-1] == ("resolve", "helm-isolation-off")
    assert ns["_sent"] == []                                          # PRESI fallback not needed


def test_off_alert_falls_back_to_presi_when_alertlib_cannot_send(ns):
    ns["_alertlib"].fire = lambda *a, **k: False                     # helm cannot read the cred SoT
    assert ns["_isolation_alert"]("entry", {"run_id": "r", "owner": "o"}) == "presi"
    assert len(ns["_sent"]) == 1 and "FORWARDING NOTHING" in ns["_sent"][0].upper().replace("IS ", "")
    assert _ev(ns, "helm_isolation_alert")[-1]["sent_via"] == "presi"


def test_testing_activation_does_not_alert(ns):
    _activate(ns, "TESTING", ttl_s=60)
    assert not _ev(ns, "helm_isolation_alert") and ns["_alertlib"].calls == []


def test_restore_clamps_remaining_to_ttl_and_mode_ceiling(ns):
    """FIX-NOW 2: a wall-clock step backward (NTP, RTC drift, hand-edited file)
    must never restore a window longer than its own ttl_s or the mode's ceiling —
    OFF's 900 s is the one ceiling that must be un-exceedable."""
    ns["_state_path"].write_text(json.dumps({"mode": "OFF", "token": "isol-a", "run_id": "d1",
                                             "ttl_s": 120, "deadline_wall": time.time() + 99999}))
    assert ns["_isolation_restore_on_start"]() == "OFF"
    assert ns["_isolation_expires_in_s"]() <= 120
    cl = _ev(ns, "helm_isolation_restore_clamped")
    assert cl and cl[-1]["clamped_to_s"] == 120 and cl[-1]["file_remaining_s"] > 900
    ns["_isolation_deactivate"]("isol-a")
    # OFF with a corrupt/oversized ttl_s in the file: the MODE ceiling (900) still wins.
    ns["_state_path"].write_text(json.dumps({"mode": "OFF", "token": "isol-b", "run_id": "d2",
                                             "ttl_s": 86400, "deadline_wall": time.time() + 86400}))
    assert ns["_isolation_restore_on_start"]() == "OFF"
    assert ns["_isolation_expires_in_s"]() <= 900
    ns["_isolation_deactivate"]("isol-b")
    # TESTING: clamped to its own ttl_s, and never above HELM_ISOLATION_MAX_TTL_S.
    ns["_state_path"].write_text(json.dumps({"mode": "TESTING", "token": "isol-c", "run_id": "d3",
                                             "ttl_s": 100, "deadline_wall": time.time() + 5000}))
    assert ns["_isolation_restore_on_start"]() == "TESTING"
    assert ns["_isolation_expires_in_s"]() <= 100
    ns["_isolation_deactivate"]("isol-c")
    # An honest in-window file is NOT clamped.
    ns["_events"].clear()
    ns["_state_path"].write_text(json.dumps({"mode": "TESTING", "token": "isol-d", "run_id": "d4",
                                             "ttl_s": 600, "deadline_wall": time.time() + 300}))
    assert ns["_isolation_restore_on_start"]() == "TESTING"
    assert 290 <= ns["_isolation_expires_in_s"]() <= 300
    assert not _ev(ns, "helm_isolation_restore_clamped")


def test_embed_keep_alive_forwarded_only_for_the_harness(ns):
    """FIX-NOW 4: any caller could otherwise pin an embedder indefinitely
    (keep_alive:-1) — the HELM-73 over_cap condition this feature suppresses."""
    fwd = {"model": "nomic-embed-text", "input": "pin"}
    assert ns["_embed_apply_keep_alive"](fwd, {"keep_alive": -1}, "helm-bench-warmpin") is True
    assert fwd["keep_alive"] == -1
    fwd = {"model": "nomic-embed-text", "input": "pin"}
    assert ns["_embed_apply_keep_alive"](fwd, {"keep_alive": -1}, "example-grader-embed") is False
    assert "keep_alive" not in fwd
    drop = _ev(ns, "embed_keep_alive_dropped")
    assert drop and drop[-1]["agent_id"] == "example-grader-embed" and drop[-1]["keep_alive"] == -1
    fwd = {"model": "m", "input": "x"}
    assert ns["_embed_apply_keep_alive"](fwd, {}, "example-memory") is False   # nothing asked, nothing logged
    assert "keep_alive" not in fwd and len(_ev(ns, "embed_keep_alive_dropped")) == 1
    fwd = {"model": "m", "input": "x"}
    assert ns["_embed_apply_keep_alive"](fwd, {"keep_alive": "5m"}, None) is False
    assert len(_ev(ns, "embed_keep_alive_dropped")) == 2


def test_off_alert_disabled_is_logged_not_silent(ns):
    ns["_conf"]["HELM_ISOLATION_ALERT_ENABLED"] = "false"
    assert ns["_isolation_alert"]("entry", {"run_id": "r"}) == "disabled"
    assert _ev(ns, "helm_isolation_alert")[0]["sent_via"] == "disabled"


def test_persist_and_restore_in_window(ns):
    tok = _activate(ns, "TESTING", ttl_s=600, run_id="bench-0099", owner_pid=os.getpid())
    ns["_isolation_admit"]("example-grader-embed")
    with ns["_ISOLATION_LOCK"]:
        ns["_isolation_persist_locked"]()
    doc = json.loads(ns["_state_path"].read_text())
    assert doc["token"] == tok and doc["blocked_total"] == 1 and "deadline_mono" not in doc
    # Simulate a HELM restart: fresh idle struct, then restore from the file.
    ns["_ISOLATION"].clear(); ns["_ISOLATION"].update(ns["_isolation_idle_state"]())
    assert ns["_isolation_mode"]() == "TRAFFIC"
    assert ns["_isolation_restore_on_start"]() == "TESTING"
    assert ns["_isolation_mode"]() == "TESTING"
    assert ns["_ISOLATION"]["token"] == tok and ns["_ISOLATION"]["blocked_total"] == 1
    assert ns["_ISOLATION"]["restored"] == 1
    assert 0 < ns["_isolation_expires_in_s"]() <= 600
    assert _ev(ns, "helm_isolation_restored")[0]["run_id"] == "bench-0099"


# ==========================================================================
# Exempt roster + decision truth table
# ==========================================================================

@pytest.mark.parametrize("aid", ["example-memory", "Example-Memory-recall", "example-memory-search-embed", "example-memory-index-canon",
                                 "example-memory-augment", "example-memory-chain", "example-memory-bridge", "helm-bench", "helm-bench-probe",
                                 "helm-bench-warmpin", "example-memory-probe"])
def test_exempt_identities(ns, aid):
    assert ns["_isolation_exempt"](aid) is True


@pytest.mark.parametrize("aid", ["example-cabinet", "vp-finance", "example-crawler", "example-grader-embed", "embed",
                                 "legacy", "mem", "th", "spark", "", None, "isolation-selftest",
                                 "example-app", "brand_risk"])
def test_not_exempt_identities(ns, aid):
    assert ns["_isolation_exempt"](aid) is False


def test_extra_exempt_adds_never_replaces(ns):
    ns["_conf"]["HELM_ISOLATION_EXTRA_EXEMPT"] = "example-grader-embed, Example-Crawler"
    assert ns["_isolation_exempt"]("example-grader-embed") is True
    assert ns["_isolation_exempt"]("example-crawler-crawl") is True
    assert ns["_isolation_exempt"]("example-memory-search") is True             # still there
    assert ns["_isolation_exempt"]("example-cabinet") is False


def test_no_request_body_opt_out_by_signature(ns):
    import inspect
    assert list(inspect.signature(ns["_isolation_exempt"]).parameters) == ["agent_id"]
    assert list(inspect.signature(ns["_isolation_decision"]).parameters) == ["agent_id"]


@pytest.mark.parametrize("mode", ["TRAFFIC", "TESTING", "OFF"])
@pytest.mark.parametrize("aid,exempt", [("example-memory", True), ("example-grader-embed", False),
                                        ("", False), (None, False)])
def test_decision_truth_table(ns, mode, aid, exempt):
    if mode == "TRAFFIC":
        pass                                                        # idle => TRAFFIC
    else:
        _activate(ns, mode, ttl_s=60)
    d = ns["_isolation_decision"](aid)
    if mode == "TRAFFIC":
        assert d is False                                           # TRAFFIC never blocks
    elif mode == "OFF":
        assert d is True                                            # everyone, memory included
    else:
        assert d is (not exempt)


# ==========================================================================
# Shared-helper FIX-NOW: an under-strength roster degrades PERMISSIVE
# ==========================================================================

@pytest.mark.parametrize("roster", [[], ["example-memory"], ["example-memory", "example-memory-search"], ["embed"]])
def test_fixnow_empty_or_short_roster_falls_back_to_builtin_memory_roster(ns, roster):
    """Review round 1 (adopted FILE→FIX-NOW): an under-strength census roster
    falls back to the HARDCODED memory roster — memory stays exempt, thermal RED
    keeps protecting the hardware from everyone else, TESTING keeps isolating
    non-memory callers. Never "exempt everyone"."""
    ns["_priorities"]["memory_roster"] = list(roster)   # ST-004 D2: the roster key, not never_cloud
    assert ns["_memory_roster_degraded"]() is True
    for aid in ("example-memory", "Example-Memory-recall", "example-memory-search-embed", "example-memory-augment", "example-memory-index-canon",
                "example-memory-chain", "example-memory-bridge"):
        assert ns["_is_memory_critical_caller"](aid) is True, aid    # memory NEVER silenced
    for aid in ("example-cabinet", "example-grader-embed", "embed", "example-crawler", "", None):
        assert ns["_is_memory_critical_caller"](aid) is False, aid   # everyone else still governed
    assert ns["_thermal_defer_decision"]("example-cabinet", "RED") is True   # thermal RED still protects
    assert ns["_thermal_defer_decision"]("example-memory", "RED") is False
    _activate(ns, "TESTING", ttl_s=60)
    assert ns["_isolation_decision"]("example-grader-embed") is True        # TESTING still isolates
    assert ns["_isolation_decision"]("example-memory") is False         # memory still admitted
    assert ns["_isolation_admit"]("example-memory") is None
    assert ns["_isolation_admit"]("example-grader-embed")[0] == 503
    deg = _ev(ns, "helm_memory_roster_degraded")
    assert deg and deg[0]["roster_size"] == len([r for r in roster if r != "embed"])
    assert ns["_memory_roster_status"]()["memory_roster_degraded"] is True
    assert ns["_memory_roster_status"]()["memory_roster_degraded_hits"] >= 1
    body = ns["_isolation_body"]()
    assert body["memory_roster_degraded"] is True
    assert set(ns["_MEMORY_ROSTER_FALLBACK"]) <= set(body["exempt_roster"])   # inspectable
    assert "embed" not in ns["_MEMORY_ROSTER_FALLBACK"]


def test_fixnow_fallback_roster_matches_the_overlay_memory_roster(ns):
    """ST-004 D2 (review F-02): the hardcoded fallback must stay in step with the
    roster's source of truth — the overlay's memory_roster (what the sync emits into
    helm-priorities.yaml) — not with a constant pinned in this file."""
    import yaml
    overlay = Path(__file__).resolve().parent.parent / "telemetry" / "helm_priorities_overlay.yaml.example"
    roster = [k for k in yaml.safe_load(overlay.read_text())["memory_roster"]
              if k not in ns["_THERMAL_ROSTER_EXCLUDE"]]
    assert sorted(ns["_MEMORY_ROSTER_FALLBACK"]) == sorted(roster)
    assert ns["_MEMORY_ROSTER_MIN"] <= len(roster) <= ns["_MEMORY_ROSTER_MAX"]


def test_fixnow_roster_log_is_throttled_but_counted(ns):
    ns["_priorities"]["memory_roster"] = []
    for _ in range(25):
        ns["_is_memory_critical_caller"]("x")
    assert len(_ev(ns, "helm_memory_roster_degraded")) == 1
    assert ns["_memory_roster_status"]()["memory_roster_degraded_hits"] == 25


def test_fixnow_full_roster_unchanged_behaviour(ns):
    assert ns["_memory_roster_degraded"]() is False
    assert ns["_is_memory_critical_caller"]("example-cabinet") is False
    assert ns["_is_memory_critical_caller"]("example-memory") is True
    assert ns["_thermal_defer_decision"]("example-cabinet", "RED") is True
    assert not _ev(ns, "helm_memory_roster_degraded")


def test_fixnow_off_still_refuses_everyone_even_with_broken_roster(ns):
    ns["_priorities"]["memory_roster"] = []
    _activate(ns, "OFF", ttl_s=60)
    assert ns["_isolation_decision"]("example-memory") is True
    assert ns["_isolation_decision"]("example-cabinet") is True


# ==========================================================================
# Enforcement: refusal shape, counters, no I/O, bounded latency (2.8 / 11.2a)
# ==========================================================================

@pytest.mark.parametrize("mode", ["TESTING", "OFF"])
@pytest.mark.parametrize("agent", ["example-grader-embed", "example-memory", "", None])
def test_refusal_is_immediate_and_does_no_io(ns, mode, agent):
    _activate(ns, mode, ttl_s=300, run_id="bench-0042")
    ns["subprocess"] = _Raises("subprocess")
    ns["urllib"] = _Raises("urllib")
    t0 = time.monotonic()
    out = ns["_isolation_admit"](agent, model="m", path="/v1/embeddings")
    dt = time.monotonic() - t0
    if mode == "TESTING" and agent == "example-memory":
        assert out is None                                          # exempt admit, still no I/O
        assert ns["_ISOLATION"]["exempt_total"] == 1
        assert ns["_ISOLATION"]["models_routed"] == {"m": pytest.approx(time.monotonic(), abs=2)}
        return
    status, body = out
    assert status == 503
    assert dt < 0.05
    err = "helm_forwarding_off" if mode == "OFF" else "helm_isolation_active"
    assert body["error"] == err
    assert body["status"] == "deferred" and body["retry_after_ms"] > 0       # crawler superset
    assert body["isolation_mode"] == mode and body["bench_run_id"] == "bench-0042"
    assert 0 < body["isolation_expires_in_s"] <= 300
    assert body["retry_after_ms"] <= 301_000
    h = body["_meta"]["headers"]
    assert h["X-HELM-Isolation"] == mode and h["X-HELM-Admitted"] == "false"
    assert int(h["Retry-After"]) >= 1
    assert ns["_ISOLATION"]["blocked_total"] == 1
    assert ns["_ISOLATION"]["blocked_by_agent"] == {(agent or "_anonymous_"): 1}
    assert ns["_METRICS"]["isolation_blocked_total"] == 1
    ref = _ev(ns, "helm_isolation_refused")
    assert ref and ref[0]["error"] == err


def test_counters_equal_refusals(ns):
    _activate(ns, "TESTING", ttl_s=300)
    n503 = 0
    for aid in ["example-grader-embed"] * 7 + ["example-memory"] * 3 + ["example-crawler"] * 2:
        out = ns["_isolation_admit"](aid)
        n503 += out is not None
    assert n503 == 9
    st = ns["_isolation_body"]()
    assert st["blocked_total"] == 9 and st["exempt_total"] == 3
    assert st["blocked_by_agent"] == {"example-grader-embed": 7, "example-crawler": 2}
    assert st["exempt_by_agent"] == {"example-memory": 3}
    assert ns["_METRICS"]["isolation_blocked_total"] == 9
    assert ns["_METRICS"]["isolation_exempt_total"] == 3


def test_traffic_admits_everything_and_touches_nothing(ns):
    for aid in ("example-grader-embed", "example-memory", None):
        assert ns["_isolation_admit"](aid) is None
    assert ns["_ISOLATION"]["blocked_total"] == 0 and not ns["_events"]


def test_enforcement_points_sit_before_admit_in_source():
    """E1 in dispatch() and E2 in _handle_embeddings must precede
    _thermal_update()/_WAITING_ROOM.admit() (2.8): a refusal that queued would
    read as a hang to hang_watchdog and present as a random mid-bench restart."""
    src = _SRC.read_text()
    tree = ast.parse(src)

    def first_line(fn, needle):
        seg = ast.get_source_segment(src, fn).splitlines()
        for i, ln in enumerate(seg):
            if needle in ln and not ln.strip().startswith("#"):
                return i
        raise AssertionError(f"{needle!r} not in {fn.name}")

    dispatch = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    assert first_line(dispatch, "_isolation_admit(") < first_line(dispatch, "_WAITING_ROOM.admit(")
    handler = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Handler")
    emb = next(n for n in handler.body if isinstance(n, ast.FunctionDef) and n.name == "_handle_embeddings")
    assert first_line(emb, "_isolation_admit(") < first_line(emb, "_live_track_start(")
    assert first_line(emb, "_isolation_admit(") < first_line(emb, "_WAITING_ROOM.admit(")
    # The retired mechanisms are gone from the CODE (comments may still name them).
    dispatch_code = "\n".join(ln for ln in ast.get_source_segment(src, dispatch).splitlines()
                              if not ln.strip().startswith("#"))
    assert 'HELM_BENCH_MAINTENANCE_ALLOW' not in dispatch_code
    gpu = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_gpu_blocked")
    gpu_code = "\n".join(ln for ln in ast.get_source_segment(src, gpu).splitlines()
                         if not ln.strip().startswith("#"))
    assert '"BENCH_MODE"' not in gpu_code


def test_fallback_chain_treats_isolation_503_as_terminal_no_cloud(ns):
    """HELM-99 by another route: with CLOUD_MASTER=true a census-granted app
    could be served from cloud when the local tier 503s. The isolation 503 must
    stop the chain dead — the cloud tier is NEVER dispatched."""
    calls = []

    def dispatch(tier_spec, payload, _monitor_ctx=None):
        calls.append(tier_spec["key"])
        if tier_spec["provider"] == "ollama":
            return 503, {"error": "helm_isolation_active", "status": "deferred"}
        return 200, {"response": "CLOUD ANSWERED"}
    ns["dispatch"] = dispatch
    chain = [("LOCAL_MID", {"key": "LOCAL_MID", "provider": "ollama", "model": "m"}),
             ("CLOUD_FREE", {"key": "CLOUD_FREE", "provider": "openrouter", "model": "auto",
                             "modality": "free"})]
    status, resp, _key, _spec, attempts = ns["_dispatch_with_fallback"](chain, {}, "t1", "example-grader-embed")
    assert status == 503 and resp["error"] == "helm_isolation_active"
    assert calls == ["LOCAL_MID"] and attempts == 1
    calls.clear()
    def dispatch_off(tier_spec, payload, _monitor_ctx=None):
        calls.append(tier_spec["key"])
        return (503, {"error": "helm_forwarding_off"}) if tier_spec["provider"] == "ollama" else (200, {})
    ns["dispatch"] = dispatch_off
    status, *_ = ns["_dispatch_with_fallback"](chain, {}, "t2", "example-memory")
    assert status == 503 and calls == ["LOCAL_MID"]
    # Contrast: an ORDINARY local 503 still walks the chain (unchanged behaviour).
    calls.clear()
    def dispatch_plain(tier_spec, payload, _monitor_ctx=None):
        calls.append(tier_spec["key"])
        return (502, {"error": "ollama_unreachable"}) if tier_spec["provider"] == "ollama" else (200, {})
    ns["dispatch"] = dispatch_plain
    ns["_dispatch_with_fallback"](chain, {}, "t3", "x")
    assert calls == ["LOCAL_MID", "CLOUD_FREE"]


# ==========================================================================
# Sampling, contamination, HELM-73 interaction
# ==========================================================================

def _ps(*names, exp="2026-09-05T20:00:00Z"):
    return [{"name": n, "expires_at": exp} for n in names]


def test_sample_is_noop_when_idle(ns):
    ns["_isolation_sample"](_ps("a:1"), "pid, process_name, used_gpu_memory\n123, python3, 100 MiB")
    assert ns["_ISOLATION"]["samples"] == 0 and ns["_ISOLATION"]["models_seen"] == {}


def test_sample_tracks_first_last_samples_and_baseline(ns):
    _activate(ns, "TESTING", ttl_s=600, resident=_ps("nomic-embed-text:latest"))
    ns["_isolation_sample"](_ps("nomic-embed-text:latest", "big:1"), "", now_iso="t1")
    ns["_isolation_sample"](_ps("nomic-embed-text:latest", "big:1"), "", now_iso="t2")
    seen = ns["_ISOLATION"]["models_seen"]
    assert seen["big:1"]["first_ts"] == "t1" and seen["big:1"]["last_ts"] == "t2"
    assert seen["big:1"]["samples"] == 2 and seen["big:1"]["provenance"] == "observed"
    assert ns["_ISOLATION"]["samples"] == 2
    # Nothing declared => attribution unavailable: recorded as 'undeclared_model'
    # (informational), NOT contamination, and the verdict says so.
    kinds = {c["kind"] for c in ns["_ISOLATION"]["contamination"]}
    assert kinds == {"undeclared_model"}
    with ns["_ISOLATION_LOCK"]:
        rec = ns["_isolation_run_record_locked"]()
    assert rec["isolation_verified"] is True and rec["attribution_complete"] is False
    assert [m["model"] for m in rec["models_observed"]] == ["big:1", "nomic-embed-text:latest"]


def test_sample_detects_unrouted_model_when_declared(ns):
    _activate(ns, "TESTING", ttl_s=600, models_declared=["bench:1"])
    ns["_isolation_sample"](_ps("bench:1"), "")                          # declared: fine
    assert ns["_ISOLATION"]["contamination"] == []
    ns["_isolation_sample"](_ps("bench:1", "sneaky:7b"), "")             # undeclared, unrouted
    c = ns["_ISOLATION"]["contamination"]
    assert len(c) == 1 and c[0]["kind"] == "unrouted_model" and "sneaky:7b" in c[0]["detail"]
    # A model HELM itself forwarded (exempt admit) is NOT flagged.
    ns["_isolation_admit"]("example-memory", model="nomic-embed-text")
    ns["_isolation_sample"](_ps("bench:1", "sneaky:7b", "nomic-embed-text"), "")
    assert len(ns["_ISOLATION"]["contamination"]) == 1
    # expires_at advancing on an undeclared resident without a route => activity.
    ns["_isolation_sample"](_ps("bench:1", "sneaky:7b", "nomic-embed-text", exp="2026-09-05T21:00:00Z"), "")
    kinds = [x["kind"] for x in ns["_ISOLATION"]["contamination"]]
    assert kinds.count("unrouted_model") >= 2
    with ns["_ISOLATION_LOCK"]:
        rec = ns["_isolation_run_record_locked"]()
    assert rec["isolation_verified"] is False
    assert any(r.startswith("contamination:") and "unrouted_model" in r for r in rec["isolation_verified_reasons"])


def test_sample_foreign_gpu_pid_excludes_ollama_and_owner_tree(ns):
    _activate(ns, "TESTING", ttl_s=600, owner_pid=os.getppid())
    csv = ("pid, process_name, used_gpu_memory\n"
           "4242, /usr/local/bin/ollama, 5000 MiB\n"
           f"{os.getpid()}, python3, 100 MiB\n"          # descends from owner (our parent)
           "99999999, /usr/bin/python3, 4096 MiB\n")     # foreign
    ns["_isolation_sample"](None, csv)
    c = ns["_ISOLATION"]["contamination"]
    assert len(c) == 1 and c[0]["kind"] == "foreign_gpu_pid" and "pid=99999999" in c[0]["detail"]


def test_declared_never_observed_is_model_mismatch(ns):
    _activate(ns, "TESTING", ttl_s=600, models_declared=["ghost:1"])
    with ns["_ISOLATION_LOCK"]:
        rec = ns["_isolation_run_record_locked"]()
    assert rec["contamination"][0]["kind"] == "model_mismatch"
    assert rec["isolation_verified"] is False


def test_contamination_bound_keeps_first_of_each_kind(ns):
    ns["_conf"]["HELM_ISOLATION_CONTAMINATION_MAX"] = "200"
    _activate(ns, "TESTING", ttl_s=600)
    for i in range(500):
        ns["_isolation_note_contamination"]("foreign_gpu_pid", f"pid={i}")
    lst = ns["_ISOLATION"]["contamination"]
    assert len(lst) == 200 and ns["_ISOLATION"]["contamination_overflow"] == 300
    assert lst[0]["detail"] == "pid=0" and lst[0]["first_of_kind"] is True
    # A NEW kind arriving after the cap still lands (evicting a non-first entry).
    ns["_isolation_note_contamination"]("h73_incident", "over_cap")
    ns["_isolation_note_contamination"]("unrouted_model", "m")
    lst = ns["_ISOLATION"]["contamination"]
    assert len(lst) == 200
    assert {c["kind"] for c in lst if c["first_of_kind"]} == {"foreign_gpu_pid", "h73_incident",
                                                                "unrouted_model"}
    assert lst[0]["detail"] == "pid=0"


def test_h73_restart_suppressed_during_testing_and_recorded(ns, tmp_path):
    dropin = tmp_path / "d"; dropin.mkdir()
    (dropin / "override.conf").write_text('[Service]\nEnvironment="OLLAMA_MAX_LOADED_MODELS=1"\n')
    cfg = ns["_h73_cfg"]({"HELM73_DROPIN_DIR": str(dropin), "HELM73_INCIDENT_LOG": str(tmp_path / "inc.jsonl"),
                          "HELM73_RESTART_ENABLED": "true"})
    fetch = lambda url: {"models": [{"name": "a"}, {"name": "b"}]}         # over cap => trigger
    runs = []
    def run(cmd, **k):
        runs.append(cmd)
        class R: returncode = 0; stdout = ""; stderr = ""
        return R()
    # TRAFFIC: HELM-73 restarts as before.
    r = ns["_h73_check_once"](cfg, fetch=fetch, run=run, sleep=lambda s: None, now_mono=1000.0)
    assert r["action"] == "restart" and any("restart" in c for c in runs)
    # TESTING: detect_only, incident bundle still written, contamination recorded.
    runs.clear()
    ns["_H73_STATE"]["last_incident_mono"] = None
    _activate(ns, "TESTING", ttl_s=600)
    r = ns["_h73_check_once"](cfg, fetch=fetch, run=run, sleep=lambda s: None, now_mono=5000.0)
    assert r["action"] == "detect_only"
    assert not any("restart" in " ".join(c) for c in runs if isinstance(c, list) and "systemctl" in c)
    assert ns["_ISOLATION"]["h73_incidents"] == 1
    assert ns["_ISOLATION"]["contamination"][0]["kind"] == "h73_incident"
    assert (tmp_path / "inc.jsonl").exists()
    inc = _ev(ns, "ollama_monitor_incident")[-1]
    assert inc["isolation_suppressed_restart"] is True
    # Kill-switch: suppression off => restart resumes even during TESTING.
    ns["_conf"]["HELM_ISOLATION_SUPPRESS_H73_RESTART"] = "false"
    ns["_H73_STATE"]["last_incident_mono"] = None
    runs.clear()
    r = ns["_h73_check_once"](cfg, fetch=fetch, run=run, sleep=lambda s: None, now_mono=9000.0)
    assert r["action"] == "restart"


def test_h73_not_suppressed_under_off_or_traffic(ns):
    assert ns["_isolation_h73_restart_suppressed"]() is False
    _activate(ns, "OFF", ttl_s=60)
    assert ns["_isolation_h73_restart_suppressed"]() is False


def test_loop_tick_uses_h73_fetch_and_persists(ns):
    _activate(ns, "TESTING", ttl_s=600)
    cfg = ns["_h73_cfg"]({})
    fetch = lambda url: {"models": [{"name": "x:1", "expires_at": "e"}]}
    class R: returncode = 0; stdout = "pid, process_name, used_gpu_memory\n"; stderr = ""
    ns["_isolation_loop_tick"](cfg, fetch=fetch, run=lambda *a, **k: R())
    assert ns["_ISOLATION"]["samples"] == 1 and "x:1" in ns["_ISOLATION"]["models_seen"]
    assert json.loads(ns["_state_path"].read_text())["samples"] == 1
    assert ns["_isolation_loop_active"]() is True
    ns["_isolation_deactivate"](ns["_ISOLATION"]["token"])
    assert ns["_isolation_loop_active"]() is False


# ==========================================================================
# Visibility: /v1/pressure additive keys, headers, /healthz-style forwarding, /callers, metrics
# ==========================================================================

def test_pressure_state_gains_additive_isolation_keys_without_touching_state(ns):
    ns["_WAITING_ROOM"] = ns["_real_wr"]
    ns["_thermal_zone_files"] = lambda root=None: []
    p = ns["_pressure_state"]()
    assert p["isolation_mode"] == "TRAFFIC" and p["isolation_run_id"] is None
    assert p["exempt_roster_size"] == 6 and p["memory_roster_degraded"] is False
    base_state = p["state"]
    _activate(ns, "OFF", ttl_s=60, run_id="diag-1")
    p = ns["_pressure_state"]()
    assert p["isolation_mode"] == "OFF" and p["isolation_run_id"] == "diag-1"
    assert 0 < p["isolation_expires_in_s"] <= 60
    assert p["state"] == base_state                                  # 2.1: never influences state
    h = ns["_pressure_headers"](p)
    assert h["X-HELM-Isolation"] == "OFF"


def test_metrics_by_agent_bounded_and_prometheus_emits_isolation(ns):
    for i in range(250):
        ns["_record_metric"]({"agent_id": f"a{i}", "status": 200})
    ba = ns["_METRICS"]["by_agent"]
    assert len(ba) == 201 and ba["_other_"] == 50
    ns["_record_metric"]({"agent_id": "a0", "status": 200})
    assert ba["a0"] == 2                                             # existing keys keep counting
    txt = ns["_metrics_prometheus"](ns["_metrics_snapshot"]())
    assert "helm_isolation_blocked_total 0" in txt and 'helm_by_agent{key="a0"} 2' in txt


def test_callers_body_groups_registered_exempt_unattributed(ns, tmp_path):
    ns["_apps"] = {"apps": {"KVASXXXX": {"name": "example-grader"}, "MEMMXXXX": {"name": "example-memory"}}}
    now = datetime.now(timezone.utc)
    lines = []
    for aid, model in [("example-grader-embed", "nomic"), ("example-grader-embed", "nomic"), ("example-memory", "nomic"),
                       (None, "e2b"), ("unknownbot", "e2b")]:
        lines.append(json.dumps({"ts": now.isoformat(), "event": "embed", "agent_id": aid,
                                 "model": model, "priority": 3, "status": 200}))
    lines.append(json.dumps({"ts": now.isoformat(), "event": "config_loaded"}))   # not a live event
    Path(ns["LOG_PATH"]).write_text("\n".join(lines) + "\n")
    b = ns["_callers_body"](3600, 50)
    assert b["total"] == 5 and b["callers_distinct"] == 4 and b["truncated"] is False
    by = {c["agent_id"]: c for c in b["callers"]}
    assert by["example-grader-embed"]["n"] == 2 and by["example-grader-embed"]["registered"] is True
    assert by["example-grader-embed"]["exempt_under_isolation"] is False
    assert by["example-memory"]["exempt_under_isolation"] is True and by["example-memory"]["registered"] is True
    assert by["unknownbot"]["registered"] is False
    assert by[None]["n"] == 1 and b["unattributed"] == {"n": 1, "pct": 20.0}
    assert b["callers"][0]["agent_id"] == "example-grader-embed"            # sorted by n desc
    assert b["isolation_mode"] == "TRAFFIC"
    assert ns["_callers_body"](3600, 1)["callers"][0]["agent_id"] == "example-grader-embed" and \
        len(ns["_callers_body"](3600, 1)["callers"]) == 1


def test_callers_body_missing_log_is_empty_not_error(ns):
    b = ns["_callers_body"](60, 10)
    assert b["total"] == 0 and b["callers"] == [] and b["unattributed"]["pct"] == 0.0


# ==========================================================================
# Config example: every key parses clean through the proxy's own parser
# ==========================================================================

def test_conf_example_keys_are_clean_and_retired_keys_gone(ns):
    conf = ns["_parse_kv_conf"](str(_SRC.parent / "config" / "helm.conf.example"))
    keys = [k for k in ns["_ISOLATION_DEFAULTS"]] + ["HELM_BENCHMARK_MODE", "HELM_BENCH_RUNS_KEEP"]
    for k in keys:
        assert k in conf, k
        assert "#" not in conf[k] and conf[k] == conf[k].strip(), (k, conf[k])
    assert conf["HELM_BENCHMARK_MODE"] == "TRAFFIC"                 # the dangerous one
    assert "BENCH_MODE" not in conf and "HELM_BENCH_MAINTENANCE_ALLOW" not in conf
    # And the parsed values round-trip through the readers to the documented defaults.
    ns["_conf"] = conf
    assert ns["_isolation_mode"]() == "TRAFFIC" and ns["_isolation_enabled"]() is True
    assert ns["_isolation_conf"]("HELM_ISOLATION_OFF_MAX_TTL_S", int) == 900
    assert ns["_isolation_conf"]("HELM_ISOLATION_MAX_TTL_S", int) == 86400


def test_deferred_body_is_superset_of_crawler_shape(ns):
    b = ns["_isolation_deferred_body"]("TESTING", "r", 10, 5000)
    for k in ("status", "reason", "retry_after_ms", "message"):
        assert k in b
    assert b["status"] == "deferred"
    assert "not a HELM outage" in b["message"]                     # 3.1a: fallback clients must not bypass
    assert ns["_isolation_deferred_body"]("OFF", None, 5, 1000)["reason"] == "helm_forwarding_off"


# ==========================================================================
# 20260930 — ':latest' tag normalisation (bench-0027..0030 false unrouted_model)
# ==========================================================================

def test_model_key_strips_only_latest_tag(ns):
    k = ns["_isolation_model_key"]
    assert k("nomic-embed-text:latest") == "nomic-embed-text"
    assert k("nomic-embed-text") == "nomic-embed-text"
    assert k("qwen3-embedding:0.6b-q8_0") == "qwen3-embedding:0.6b-q8_0"   # real tag kept
    assert k(" mxbai-embed-large:latest ") == "mxbai-embed-large"
    assert k(None) == ""


def test_helm_routed_untagged_model_is_not_flagged_when_ps_reports_latest(ns):
    """bench-0029/0030: example-memory-index-access routed 'nomic-embed-text' through HELM every
    ~20 s; /api/ps reports 'nomic-embed-text:latest'; expires_at advanced on each
    call and the sampler flagged unrouted_model because the two names never
    matched. Same for mxbai (example-memory-index-embed, example-embed-probe)."""
    _activate(ns, "TESTING", ttl_s=600, models_declared=["bench:1"],
              resident=_ps("nomic-embed-text:latest", "mxbai-embed-large:latest"))
    ns["_isolation_sample"](_ps("bench:1", "nomic-embed-text:latest", "mxbai-embed-large:latest"), "")
    assert ns["_ISOLATION"]["contamination"] == []
    ns["_isolation_admit"]("example-memory-index-access", model="nomic-embed-text", path="/api/embed")
    ns["_isolation_admit"]("example-memory-index-embed", model="mxbai-embed-large", path="/api/embed")
    assert set(ns["_ISOLATION"]["models_routed"]) == {"nomic-embed-text", "mxbai-embed-large"}
    ns["_isolation_sample"](_ps("bench:1", "nomic-embed-text:latest", "mxbai-embed-large:latest",
                                exp="2026-09-05T21:00:00Z"), "")
    assert ns["_ISOLATION"]["contamination"] == []
    # Observed names stay RAW (display), only the comparison is normalised.
    assert "nomic-embed-text:latest" in ns["_ISOLATION"]["models_seen"]


def test_unrouted_advance_is_still_flagged_after_normalisation(ns):
    """The Example-Memory-Augment direct-:11434 case (bench-0027/0028 mxbai): no HELM route at all
    => still contamination. Normalisation must not hide real bypasses."""
    _activate(ns, "TESTING", ttl_s=600, models_declared=["bench:1"],
              resident=_ps("mxbai-embed-large:latest"))
    ns["_isolation_sample"](_ps("bench:1", "mxbai-embed-large:latest"), "")
    ns["_isolation_sample"](_ps("bench:1", "mxbai-embed-large:latest", exp="2026-09-05T21:00:00Z"), "")
    c = ns["_ISOLATION"]["contamination"]
    assert len(c) == 1 and c[0]["kind"] == "unrouted_model" and "mxbai-embed-large:latest" in c[0]["detail"]


def test_declared_untagged_matches_observed_latest_no_model_mismatch(ns):
    """bench-0027: --declare mxbai-embed-large, /api/ps says mxbai-embed-large:latest
    => was 'declared model never observed resident'."""
    _activate(ns, "TESTING", ttl_s=600, models_declared=["mxbai-embed-large"])
    ns["_isolation_sample"](_ps("mxbai-embed-large:latest"), "")
    assert ns["_ISOLATION"]["contamination"] == []           # declared => never unrouted
    ns["_isolation_sample"](_ps("mxbai-embed-large:latest", exp="2026-09-05T21:00:00Z"), "")
    assert ns["_ISOLATION"]["contamination"] == []
    with ns["_ISOLATION_LOCK"]:
        rec = ns["_isolation_run_record_locked"]()
    assert [c["kind"] for c in rec["contamination"]] == []
    assert rec["isolation_verified"] is True
