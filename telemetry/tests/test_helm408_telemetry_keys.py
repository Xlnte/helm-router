"""HELM-408 (D13, D14): the DSN variable name and the census table are config keys with generic defaults."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "telemetry"))

import helm_priorities_sync as sync  # noqa: E402


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_census_table_default_override_and_identifier_validation(monkeypatch):
    monkeypatch.delenv("HELM_CENSUS_TABLE", raising=False)
    assert sync.census_table() == "census.systems"
    monkeypatch.setenv("HELM_CENSUS_TABLE", "ops.census")
    assert sync.census_table() == "ops.census"
    for bad in ("census", "a.b.c", "x; DROP TABLE y", "Census.Systems", ""):
        monkeypatch.setenv("HELM_CENSUS_TABLE", bad)
        with pytest.raises(sync.SyncError):
            sync.census_table()


def test_generated_header_names_the_configured_census_table(monkeypatch):
    monkeypatch.setenv("HELM_CENSUS_TABLE", "ops.census")
    text = sync.generate_yaml([{"system_key": "a", "default_priority": 5, "never_cloud": False}], {})
    assert "AUTO-GENERATED from ops.census" in text


def test_ingest_reads_the_configured_dsn_variable(tmp_path, monkeypatch):
    ing = _load("helm_ingest_408", "telemetry/ingest.py")
    env = tmp_path / "t.env"
    env.write_text("HELM_TELEMETRY_DSN=postgresql://default\nOTHER_DSN=postgresql://other\n")
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.setenv("HELM_TELEMETRY_ENV_FILE", str(env))
    monkeypatch.delenv("HELM_TELEMETRY_DSN_VAR", raising=False)
    assert ing.pgurl() == "postgresql://default"
    monkeypatch.setenv("HELM_TELEMETRY_DSN_VAR", "OTHER_DSN")
    assert ing.pgurl() == "postgresql://other"


def test_null_events_dsn_variable_default_and_override(monkeypatch):
    monkeypatch.delenv("HELM_TELEMETRY_DSN_VAR", raising=False)
    ne = _load("helm_null_events_408", "status/null_events.py")
    assert ne.DSN_VAR == "HELM_TELEMETRY_DSN"
    monkeypatch.setenv("HELM_TELEMETRY_DSN_VAR", "OTHER_DSN")
    assert _load("helm_null_events_408b", "status/null_events.py").DSN_VAR == "OTHER_DSN"
