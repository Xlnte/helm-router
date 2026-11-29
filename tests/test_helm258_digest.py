"""HELM-258 — nightly digest: read-only monitor DB fails visibly, route volume
comes from route.jsonl (+ .1), and the digest still posts its other sections.

Fixture-only: temp SQLite files and temp JSONL logs. Nothing reaches the live
DB (/srv/helm/data), /var/log/helm, HELM (:18790) or Telegram — the script run
uses HELM_DIGEST_DRY_RUN=1 and HELM_ROOT pointed at this checkout.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))

from helm_monitor import repository, route_volume  # noqa: E402
from helm_monitor.command_handlers.helm_status import handle_helm_command  # noqa: E402

NOW = datetime(2026, 10, 19, 2, 0, 0, tzinfo=timezone.utc)  # 22:00 EDT 20261018


# ---------------------------------------------------------------- fixtures --

@pytest.fixture
def db(tmp_path, monkeypatch):
    """A fresh, initialised monitor DB at a temp path, wired through HELM_DB_PATH."""
    path = tmp_path / "helm_monitoring.sqlite3"
    monkeypatch.setenv("HELM_DB_PATH", str(path))
    repository._initialized = False
    repository.init_db()
    yield path
    repository._initialized = False


def _make_readonly(path: Path) -> None:
    # Mirrors the live defect: SQLite falls back to a read-only open when it
    # cannot O_RDWR the file. Root ignores modes, so the check is meaningless there.
    if os.geteuid() == 0:
        pytest.skip("file modes do not bind root")
    path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    repository._initialized = False  # force the init path to run against the read-only file


def _ev(ts: datetime, event="legacy_route", **kw) -> str:
    d = {"event": event, "ts": ts.isoformat(), "provider": "ollama",
         "classification": "drafting", "status": 200, "gpu_blocked": False}
    d.update(kw)
    return json.dumps(d)


# ------------------------------------------------------------- repository --

def test_get_today_state_create_false_does_not_insert(db):
    state = repository.get_today_state(create=False)
    assert state.spend_date == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT count(*) FROM or_daily_state").fetchone()[0] == 0
    conn.close()
    repository.get_today_state()  # default still creates the row (spend_tracker path)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT count(*) FROM or_daily_state").fetchone()[0] == 1
    conn.close()


def test_db_write_check_none_when_writable(db):
    assert repository.db_write_check() is None


def test_db_write_check_names_readonly(db):
    _make_readonly(db)
    problem = repository.db_write_check()
    assert problem is not None
    assert "readonly" in problem.lower()
    assert problem.startswith("OperationalError")


def test_get_today_state_readonly_db_read_path_does_not_raise(db):
    _make_readonly(db)
    state = repository.get_today_state(create=False)   # the digest's read
    assert state.total_spend_usd == 0.0
    with pytest.raises(sqlite3.OperationalError):       # the write path still fails loudly
        repository.get_today_state(create=True)


# ------------------------------------------------------------ helm_status --

def test_helm_status_readonly_db_reports_not_writable(db):
    _make_readonly(db)
    report = handle_helm_command("")
    assert "HELM STATUS" in report
    assert "MONITOR DB NOT WRITABLE" in report
    assert str(db) in report
    assert f"uid {os.geteuid()}" in report
    assert "readonly" in report.lower()


def test_helm_status_writable_db_has_no_warning(db):
    report = handle_helm_command("")
    assert "HELM STATUS" in report
    assert "NOT WRITABLE" not in report


# ----------------------------------------------------------- route_volume --

def test_tally_counts_completion_events_in_window(tmp_path):
    live = tmp_path / "route.jsonl"
    lines = [
        _ev(NOW - timedelta(hours=1)),                                   # in
        _ev(NOW - timedelta(hours=2), event="route", status=503, gpu_blocked=True),
        _ev(NOW - timedelta(hours=3), event="embed", provider="ollama", classification=None),
        _ev(NOW - timedelta(hours=4), event="dispatch_succeeded"),       # not a completion event
        _ev(NOW - timedelta(hours=5), event="thermal_transition"),       # noise
        _ev(NOW - timedelta(hours=25)),                                  # out of window
        "not json at all",
        '{"event":"legacy_route","ts":"' + (NOW - timedelta(minutes=5)).isoformat() + '","provider":"ollama"}',
    ]
    live.write_text("\n".join(lines) + "\n")
    rv = route_volume.tally([str(live) + ".1", str(live)], now=NOW)
    assert rv.total == 4
    assert rv.errors == 1
    assert rv.gpu_blocked == 1
    assert rv.by_event == {"legacy_route": 2, "route": 1, "embed": 1}
    assert rv.by_classification["-"] == 2          # embed has None, compact line has none
    assert rv.bad_lines == 0                       # pre-filter drops the non-JSON line before parse
    assert rv.files_read == [str(live)]
    assert not rv.degraded
    text = route_volume.format_tally(rv)
    assert text.startswith("Route volume (24h): 4 events, 1 errors, 1 GPU-blocked")
    assert "<b>" not in text


def test_tally_reads_recent_rotation_and_skips_old_one(tmp_path):
    live = tmp_path / "route.jsonl"
    rot = tmp_path / "route.jsonl.1"
    live.write_text(_ev(NOW - timedelta(hours=1)) + "\n")
    rot.write_text(_ev(NOW - timedelta(hours=20)) + "\n" + _ev(NOW - timedelta(hours=30)) + "\n")
    os.utime(rot, (NOW.timestamp(), (NOW - timedelta(hours=19)).timestamp()))   # rotated 19h ago
    rv = route_volume.tally([str(rot), str(live)], now=NOW)
    assert rv.total == 2 and rv.files_read == [str(rot), str(live)]

    os.utime(rot, (NOW.timestamp(), (NOW - timedelta(days=6)).timestamp()))     # rotated last week
    rv = route_volume.tally([str(rot), str(live)], now=NOW)
    assert rv.total == 1
    assert rv.files_skipped == [str(rot)] and rv.files_read == [str(live)]


def test_tally_missing_live_log_is_degraded_not_zero(tmp_path):
    missing = tmp_path / "route.jsonl"
    rv = route_volume.tally(route_volume.candidate_paths(str(missing)), now=NOW)
    assert rv.degraded
    assert rv.total == 0 and rv.files_read == []
    assert rv.problems == [f"route log missing: {missing}"]
    text = route_volume.format_tally(rv)
    assert "UNAVAILABLE" in text and str(missing) in text
    assert "0 events" not in text


def test_tally_default_honours_helm_log_env(tmp_path, monkeypatch):
    live = tmp_path / "route.jsonl"
    live.write_text(_ev(datetime.now(timezone.utc) - timedelta(minutes=1)) + "\n")
    monkeypatch.setenv("HELM_LOG", str(live))
    rv = route_volume.tally_default()
    assert rv.total == 1 and not rv.degraded


def test_completion_events_mirror_proxy_live_event_types():
    src = (_REPO / "helm-proxy-v2.py").read_text()
    marker = "_LIVE_EVENT_TYPES = ("
    i = src.index(marker) + len(marker)
    proxy = tuple(s.strip().strip('"') for s in src[i:src.index(")", i)].split(","))
    assert route_volume.COMPLETION_EVENTS == proxy


# ------------------------------------------------------ the digest script --

def _run_digest(env_extra: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HELM_")}
    env.update({"HELM_ROOT": str(_REPO), "HELM_DIGEST_DRY_RUN": "1",
                "HELM_CONF": "/nonexistent/helm.conf"})
    env.update(env_extra)
    return subprocess.run(["/usr/bin/bash", str(_REPO / "scripts" / "helm-digest.sh")],
                          env=env, capture_output=True, text=True, timeout=60)


def test_digest_script_healthy_run_exit_0(db, tmp_path):
    live = tmp_path / "route.jsonl"
    live.write_text(_ev(datetime.now(timezone.utc) - timedelta(minutes=1)) + "\n")
    cp = _run_digest({"HELM_DB_PATH": str(db), "HELM_LOG": str(live)})
    assert cp.returncode == 0, cp.stderr
    assert "Nightly HELM digest" in cp.stdout
    assert "HELM STATUS" in cp.stdout
    assert "Route volume (24h): 1 events" in cp.stdout
    assert "DEGRADED" not in cp.stdout
    assert "digest sent" in cp.stdout


def test_digest_script_readonly_db_posts_other_sections_exit_3(db, tmp_path):
    _make_readonly(db)
    live = tmp_path / "route.jsonl"
    live.write_text(_ev(datetime.now(timezone.utc) - timedelta(minutes=1)) + "\n")
    cp = _run_digest({"HELM_DB_PATH": str(db), "HELM_LOG": str(live)})
    assert cp.returncode == 3, cp.stderr
    assert "DEGRADED" in cp.stdout
    assert "MONITOR DB NOT WRITABLE" in cp.stdout
    assert "Route volume (24h): 1 events" in cp.stdout     # the other section still posts
    assert "Traceback" not in cp.stdout                      # tracebacks go to the journal, not TG
    assert "DEGRADED" in cp.stderr


def test_digest_script_missing_route_log_exit_3(db, tmp_path):
    cp = _run_digest({"HELM_DB_PATH": str(db), "HELM_LOG": str(tmp_path / "nope.jsonl")})
    assert cp.returncode == 3, cp.stderr
    assert "Route volume (24h): UNAVAILABLE" in cp.stdout
    assert "route log missing" in cp.stdout
    assert "helm.log missing" not in cp.stdout
    assert "HELM STATUS" in cp.stdout


def test_digest_script_unreadable_db_section_unavailable_exit_3(tmp_path):
    cp = _run_digest({"HELM_DB_PATH": str(tmp_path / "no" / "dir" / "x.sqlite3"),
                      "HELM_LOG": str(tmp_path / "nope.jsonl")})
    # mkdir in init_db creates the dir, so force a hard failure with a bogus file instead
    bogus = tmp_path / "bogus.sqlite3"
    bogus.write_text("this is not a database")
    cp = _run_digest({"HELM_DB_PATH": str(bogus), "HELM_LOG": str(tmp_path / "nope.jsonl")})
    assert cp.returncode == 3, cp.stderr
    assert "HELM STATUS: UNAVAILABLE" in cp.stdout
    assert "DatabaseError" in cp.stdout
    assert "Traceback" in cp.stderr and "Traceback" not in cp.stdout
