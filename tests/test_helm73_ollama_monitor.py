"""HELM-73 tests: ollama health + hang monitor INSIDE helm-proxy-v2.py.

TDD — written before the implementation existed in the proxy.

SAFETY (same harness pattern as test_helm_stage1.py / test_helm_permissions.py):
the proxy module is NEVER imported. The HELM-73 functions + the HELM-65
saturation-window globals they build on are extracted from the candidate source
with `ast` and exec'd in an isolated namespace — no port bind, no network, no
config reads, no side effects. Every side-effecting dependency of the check
(subprocess runner, HTTP fetcher, clock, incident-log path) is injected — no
test can touch systemctl, ollama, or /var/log/helm.

Run:  python3 -m pytest <old-home>/test_helm73_ollama_monitor.py -q
Env:  HELM73_SRC=/path/to/proxy.py overrides the source searched.
"""
import ast
import collections
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest
from _proxy_paths import add_proxy_paths  # noqa: E402

_SEARCH = [
    os.environ.get("HELM73_SRC") or "",
    str(Path(__file__).resolve().parents[1] / "helm-proxy-v2.py"),  # INFRA-464: repo copy, <old-home> archived
]

_WANTED_FUNCS = {
    # HELM-73 (new)
    "_h73_cfg", "_h73_bool", "_h73_read_max_loaded_models", "_h73_over_cap",
    "_h73_loaded_models", "_h73_failure_count", "_h73_capture_nvidia_smi",
    "_h73_append_incident", "_h73_restart_ollama", "_h73_verify_recovery",
    "_h73_check_once", "_h73_status",
    # HELM-65 (existing — the in-memory rolling window HELM-73 reads)
    "_record_ollama_outcome",
    # INFRA-464: _h73_cfg's malformed-value path (PR #3 FN-3). Until 20261019 this
    # test read a frozen Aug-21 copy at <old-home> that predated it, so the gap hid.
    "_conf_bad_value",
}
_WANTED_CONSTS = {
    "_OLLAMA_OUTCOMES", "_OLLAMA_OUTCOMES_LOCK", "_OLLAMA_5XX_WINDOW_SECS",
    "_H73_STATE", "_H73_STATE_LOCK", "_H73_ENV_RE",
    "_CONF_BAD_VALUE_LOCK", "_CONF_BAD_VALUE_FAULT", "_CONF_BAD_VALUE_LOG_INTERVAL_S",
}


def _load_pure_namespace():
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
    ns = {
        "os": os, "re": re, "json": json, "time": time,
        "threading": threading, "subprocess": subprocess,
        "urllib": urllib, "datetime": datetime, "timezone": timezone,
        "_collections": collections,
        "log_line": lambda *a, **k: None,   # no-op: no route.jsonl writes in tests
        "_conf": {},                        # empty conf => documented defaults
    }
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(src_path), "exec"), ns)
    missing = _WANTED_FUNCS - set(ns)
    assert not missing, f"functions not found in {src_path}: {missing}"
    return ns, src_path


NS, SRC = _load_pure_namespace()

_h73_cfg = NS["_h73_cfg"]
_h73_bool = NS["_h73_bool"]
_h73_read_max_loaded_models = NS["_h73_read_max_loaded_models"]
_h73_over_cap = NS["_h73_over_cap"]
_h73_loaded_models = NS["_h73_loaded_models"]
_h73_failure_count = NS["_h73_failure_count"]
_h73_append_incident = NS["_h73_append_incident"]
_h73_restart_ollama = NS["_h73_restart_ollama"]
_h73_verify_recovery = NS["_h73_verify_recovery"]
_h73_check_once = NS["_h73_check_once"]
_h73_status = NS["_h73_status"]
_record_ollama_outcome = NS["_record_ollama_outcome"]


@pytest.fixture(autouse=True)
def _reset_shared_state():
    """Every test starts with an empty outcomes window + pristine monitor state."""
    with NS["_OLLAMA_OUTCOMES_LOCK"]:
        NS["_OLLAMA_OUTCOMES"].clear()
    with NS["_H73_STATE_LOCK"]:
        NS["_H73_STATE"].update({
            "last_restart_mono": None, "last_incident_mono": None,
            "last_check_mono": None, "last_triggers": [],
            "checks_total": 0, "incidents_total": 0, "restarts_total": 0,
            "last_restart_rc": None, "last_recovered": None,
        })
    yield


# ---------------------------------------------------------------- config parse

class TestReadMaxLoadedModels:
    def test_parses_value_from_override_conf(self, tmp_path):
        (tmp_path / "override.conf").write_text(
            '[Service]\n# comment\nEnvironment="OLLAMA_MAX_LOADED_MODELS=5"\n'
            'Environment="OLLAMA_KEEP_ALIVE=4500s"\n')
        assert _h73_read_max_loaded_models(str(tmp_path)) == 5

    def test_last_dropin_wins_lexical_order(self, tmp_path):
        # systemd applies drop-ins in lexical order; a later file overrides.
        (tmp_path / "10-a.conf").write_text('[Service]\nEnvironment="OLLAMA_MAX_LOADED_MODELS=3"\n')
        (tmp_path / "20-b.conf").write_text('[Service]\nEnvironment="OLLAMA_MAX_LOADED_MODELS=7"\n')
        assert _h73_read_max_loaded_models(str(tmp_path)) == 7

    def test_ignores_commented_out_assignments(self, tmp_path):
        # this box's documented habit: Environment= lines get commented out
        # inline (OLLAMA_NUM_PARALLEL, June->July). A stale commented value
        # after the active one must NOT become the cap.
        (tmp_path / "override.conf").write_text(
            '[Service]\nEnvironment="OLLAMA_MAX_LOADED_MODELS=3"\n'
            '# Environment="OLLAMA_MAX_LOADED_MODELS=9"\n'
            '; Environment="OLLAMA_MAX_LOADED_MODELS=11"\n')
        assert _h73_read_max_loaded_models(str(tmp_path)) == 3

    def test_missing_value_returns_none(self, tmp_path):
        (tmp_path / "override.conf").write_text('[Service]\nEnvironment="OLLAMA_HOST=0.0.0.0"\n')
        assert _h73_read_max_loaded_models(str(tmp_path)) is None

    def test_missing_dir_returns_none(self, tmp_path):
        assert _h73_read_max_loaded_models(str(tmp_path / "nope")) is None


class TestCfg:
    def test_defaults(self):
        cfg = _h73_cfg(env={})
        assert cfg["enabled"] is True
        assert cfg["restart_enabled"] is False
        assert cfg["interval_s"] == 60.0
        assert cfg["fail_threshold"] == 5
        assert cfg["cooldown_s"] == 1800.0
        assert cfg["ollama_url"] == "http://127.0.0.1:11434"
        assert cfg["dropin_dir"] == "/etc/systemd/system/ollama.service.d"
        assert cfg["incident_log"] == "/var/log/helm/ollama-incidents.jsonl"

    def test_env_overrides(self):
        cfg = _h73_cfg(env={"HELM73_ENABLED": "false",
                            "HELM73_RESTART_ENABLED": "0",
                            "HELM73_FAIL_THRESHOLD": "9",
                            "HELM73_COOLDOWN_S": "600"})
        assert cfg["enabled"] is False
        assert cfg["restart_enabled"] is False
        assert cfg["fail_threshold"] == 9
        assert cfg["cooldown_s"] == 600.0

    def test_conf_fallback_when_env_absent(self):
        NS["_conf"]["HELM73_FAIL_THRESHOLD"] = "7"
        try:
            assert _h73_cfg(env={})["fail_threshold"] == 7
        finally:
            NS["_conf"].pop("HELM73_FAIL_THRESHOLD", None)

    def test_bad_numeric_falls_back_to_default(self):
        assert _h73_cfg(env={"HELM73_FAIL_THRESHOLD": "banana"})["fail_threshold"] == 5


# ---------------------------------------------------------------- over-cap check

class TestOverCap:
    def test_triggers_when_count_exceeds_cap(self):
        assert _h73_over_cap([{"name": f"m{i}"} for i in range(6)], 5) is True

    def test_not_triggered_at_cap(self):
        assert _h73_over_cap([{"name": f"m{i}"} for i in range(5)], 5) is False

    def test_not_triggered_when_cap_unknown(self):
        # cap unparseable -> never trigger on this condition (fail safe: no restart)
        assert _h73_over_cap([{"name": "m"}] * 10, None) is False

    def test_not_triggered_when_ps_unavailable(self):
        assert _h73_over_cap(None, 5) is False


# ------------------------------------------------- failure count (HELM-65 window)

class TestFailureCount:
    def test_counts_only_5xx(self):
        for status in (200, 200, 502, 503, 404, 500):
            _record_ollama_outcome(status)
        fails, total, statuses = _h73_failure_count()
        assert fails == 3
        assert total == 6
        assert sorted(statuses) == [500, 502, 503]

    def test_empty_window(self):
        assert _h73_failure_count() == (0, 0, [])

    def test_excludes_outcomes_at_or_before_since_mono(self):
        # outcomes recorded before the last restart must never count again
        _record_ollama_outcome(502)
        _record_ollama_outcome(502)
        since = time.monotonic()
        _record_ollama_outcome(503)
        fails, total, statuses = _h73_failure_count(since_mono=since)
        assert fails == 1
        assert statuses == [503]


# ---------------------------------------------------------------- orchestration

def make_deps(tmp_path, *, loaded_count=2, cap=5, ps_ok=True, tags_ok=True,
              restart_rc=0):
    """Fake injected dependencies + a call recorder."""
    calls = {"run": [], "fetch": [], "incident_existed_at_restart": None}
    incident_log = tmp_path / "ollama-incidents.jsonl"

    def fake_fetch(url, timeout=10):
        calls["fetch"].append(url)
        if url.endswith("/api/ps"):
            if not ps_ok:
                raise OSError("connection refused")
            return {"models": [{"name": f"m{i}", "size_vram": 1}
                               for i in range(loaded_count)]}
        if url.endswith("/api/tags"):
            if not tags_ok:
                raise OSError("connection refused")
            return {"models": []}
        raise AssertionError(f"unexpected url {url}")

    def fake_run(cmd, **kw):
        calls["run"].append(cmd)
        if "systemctl" in cmd:
            # evidence-before-action: the incident bundle must already be durable
            calls["incident_existed_at_restart"] = incident_log.exists()
        class R:
            returncode = restart_rc if "systemctl" in cmd else 0
            stdout = "fake-out"
            stderr = ""
        return R()

    dropin = tmp_path / "dropin"
    dropin.mkdir(exist_ok=True)
    (dropin / "override.conf").write_text(
        f'[Service]\nEnvironment="OLLAMA_MAX_LOADED_MODELS={cap}"\n')

    cfg = _h73_cfg(env={
        "HELM73_DROPIN_DIR": str(dropin),
        "HELM73_INCIDENT_LOG": str(incident_log),
        "HELM73_RECOVERY_ATTEMPTS": "3",
        "HELM73_RECOVERY_DELAY_S": "0",
        "HELM73_RESTART_ENABLED": "true",   # HELM-329 L2: restart is opt-in; these tests exercise it
    })
    return cfg, fake_fetch, fake_run, calls, incident_log


def read_incidents(incident_log):
    if not incident_log.exists():
        return []
    return [json.loads(l) for l in incident_log.read_text().splitlines() if l.strip()]


RESTART_CMD = ["sudo", "-n", "systemctl", "restart", "ollama.service"]


class TestNoOp:
    def test_healthy_state_no_restart_no_incident(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=3)
        _record_ollama_outcome(200)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["triggers"] == []
        assert res["action"] == "none"
        assert calls["run"] == []
        assert read_incidents(log) == []


class TestOverCapTrigger:
    def test_over_cap_restarts_and_logs_incident(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6, cap=5)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["triggers"] == ["over_cap"]
        assert [c for c in calls["run"] if "systemctl" in c] == [RESTART_CMD]
        incidents = read_incidents(log)
        assert any("over_cap" in i.get("triggers", []) for i in incidents)

    def test_ps_unreachable_never_triggers_over_cap(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, ps_ok=False)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["triggers"] == []
        assert calls["run"] == []


class TestFailureRateTrigger:
    def test_failure_rate_restarts_independently_of_cap(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=2)
        for _ in range(6):                       # 6 >= threshold 5
            _record_ollama_outcome(502)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["triggers"] == ["failure_rate"]
        assert [c for c in calls["run"] if "systemctl" in c] == [RESTART_CMD]
        assert any("failure_rate" in i.get("triggers", [])
                   for i in read_incidents(log))

    def test_below_threshold_is_noop(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path)
        for _ in range(4):                       # 4 < threshold 5
            _record_ollama_outcome(502)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["action"] == "none"
        assert calls["run"] == []
        assert read_incidents(log) == []

    def test_successes_do_not_count(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path)
        for _ in range(50):
            _record_ollama_outcome(200)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["action"] == "none"


class TestIncidentBundle:
    def test_bundle_contains_required_evidence(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6, cap=5)
        _record_ollama_outcome(503)
        _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        incident = read_incidents(log)[0]
        assert incident["kind"] == "incident"
        assert incident["ts"]
        assert incident["triggers"] == ["over_cap"]
        assert incident["max_loaded_models"] == 5
        assert incident["loaded_count"] == 6
        assert len(incident["ollama_ps"]["models"]) == 6
        assert incident["nvidia_smi"] == "fake-out"   # captured via injected runner
        assert incident["failures"]["count"] == 1
        assert incident["failures"]["threshold"] == 5
        assert incident["failures"]["window_secs"] > 0

    def test_evidence_written_before_restart_command_runs(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6)
        _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert calls["incident_existed_at_restart"] is True

    def test_restart_result_logged_recovered(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6, tags_ok=True)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        results = [i for i in read_incidents(log) if i["kind"] == "restart_result"]
        assert len(results) == 1
        assert results[0]["recovered"] is True
        assert res["recovered"] is True

    def test_restart_result_logged_still_bad(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6, tags_ok=False)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        results = [i for i in read_incidents(log) if i["kind"] == "restart_result"]
        assert results and results[0]["recovered"] is False
        assert res["recovered"] is False

    def test_failed_restart_command_logged(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6, restart_rc=1)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        results = [i for i in read_incidents(log) if i["kind"] == "restart_result"]
        assert results and results[0]["restart_rc"] == 1
        assert res["recovered"] is False
        # no recovery poll after a failed restart command
        assert not any(u.endswith("/api/tags") for u in calls["fetch"])


class TestDetectOnlyMode:
    def test_restart_disabled_logs_incident_but_never_runs_systemctl(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6)
        cfg = dict(cfg, restart_enabled=False)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["action"] == "detect_only"
        assert [c for c in calls["run"] if "systemctl" in c] == []
        incidents = read_incidents(log)
        assert incidents and incidents[0]["action"] == "detect_only"


class TestCooldown:
    def test_second_trigger_within_cooldown_is_suppressed(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6)
        r1 = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert r1["action"] == "restart"
        r2 = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert r2["action"] == "suppressed_cooldown"
        # exactly one restart, and no second incident bundle (no log spam)
        assert [c for c in calls["run"] if "systemctl" in c] == [RESTART_CMD]
        assert len([i for i in read_incidents(log) if i["kind"] == "incident"]) == 1

    def test_pre_restart_failures_do_not_retrigger_after_cooldown_expiry(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=2)
        for _ in range(6):
            _record_ollama_outcome(502)
        r1 = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert r1["action"] == "restart"
        # cooldown expires, but no NEW failures arrived since the restart
        with NS["_H73_STATE_LOCK"]:
            NS["_H73_STATE"]["last_incident_mono"] -= cfg["cooldown_s"] + 1
        r2 = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert r2["action"] == "none"
        assert [c for c in calls["run"] if "systemctl" in c] == [RESTART_CMD]

    def test_new_failures_after_restart_do_retrigger_after_cooldown(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=2)
        for _ in range(6):
            _record_ollama_outcome(502)
        _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        with NS["_H73_STATE_LOCK"]:
            NS["_H73_STATE"]["last_incident_mono"] -= cfg["cooldown_s"] + 1
            NS["_H73_STATE"]["last_restart_mono"] -= cfg["cooldown_s"] + 1
        for _ in range(6):                        # the wedge came BACK
            _record_ollama_outcome(502)
        r2 = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert r2["action"] == "restart"
        assert len([c for c in calls["run"] if "systemctl" in c]) == 2


class TestKillSwitch:
    def test_disabled_cfg_makes_check_once_a_noop(self, tmp_path):
        # caller-proof: the gate must live in _h73_check_once itself, not
        # only in the monitor loop.
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6)
        cfg = dict(cfg, enabled=False)
        res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        assert res["action"] == "disabled"
        assert calls["fetch"] == []
        assert calls["run"] == []
        assert read_incidents(log) == []


class TestEvidenceWriteFailure:
    def test_unwritable_incident_log_is_reported_and_restart_proceeds(self, tmp_path):
        # /var/log/helm unwritable must not silently lose the only trace —
        # an ollama_monitor_evidence_write_failed event goes to route.jsonl
        # (separate path, likely still writable) and the restart still runs.
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6)
        blocker = tmp_path / "blocker"
        blocker.write_text("")   # a FILE, so blocker/x.jsonl can never be created
        cfg = dict(cfg, incident_log=str(blocker / "x.jsonl"))
        events = []
        old_log_line = NS["log_line"]
        NS["log_line"] = lambda e, *a, **k: events.append(e)
        try:
            res = _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        finally:
            NS["log_line"] = old_log_line
        assert res["action"] == "restart"
        assert [c for c in calls["run"] if "systemctl" in c] == [RESTART_CMD]
        assert any(e.get("event") == "ollama_monitor_evidence_write_failed"
                   for e in events)


class TestStatus:
    def test_status_snapshot_reflects_activity(self, tmp_path):
        cfg, fetch, run, calls, log = make_deps(tmp_path, loaded_count=6)
        _h73_check_once(cfg, fetch=fetch, run=run, sleep=lambda s: None)
        st = _h73_status()
        assert st["checks_total"] == 1
        assert st["incidents_total"] == 1
        assert st["restarts_total"] == 1
        assert st["last_triggers"] == ["over_cap"]
        # operator can see from /healthz whether the sudo grant works
        assert st["last_restart_rc"] == 0
        assert st["last_recovered"] is True

    def test_status_is_json_serializable(self, tmp_path):
        json.dumps(_h73_status())


class TestRestartCommand:
    def test_uses_sudo_n_never_interactive(self, tmp_path):
        seen = []
        def run(cmd, **kw):
            seen.append(cmd)
            class R: returncode, stdout, stderr = 0, "", ""
            return R()
        rc, out = _h73_restart_ollama(run)
        assert rc == 0
        assert seen == [RESTART_CMD]   # sudo -n: fail loudly, never prompt

    def test_runner_exception_reported_not_raised(self, tmp_path):
        def run(cmd, **kw):
            raise OSError("sudo missing")
        rc, out = _h73_restart_ollama(run)
        assert rc == -1
        assert "sudo missing" in out


class TestVerifyRecovery:
    def test_polls_until_tags_answers(self):
        attempts = {"n": 0}
        def fetch(url, timeout=10):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise OSError("not up yet")
            return {"models": []}
        assert _h73_verify_recovery("http://x", fetch, attempts=5, delay_s=0,
                                    sleep=lambda s: None) is True
        assert attempts["n"] == 3

    def test_gives_up_after_attempts(self):
        def fetch(url, timeout=10):
            raise OSError("dead")
        assert _h73_verify_recovery("http://x", fetch, attempts=3, delay_s=0,
                                    sleep=lambda s: None) is False
