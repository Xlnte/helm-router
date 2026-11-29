"""HELM-413: ingest, residency_poll and helm_priorities_sync resolve the DSN through one helper (telemetry/dsn.py)."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "telemetry"))

import dsn  # noqa: E402
import helm_priorities_sync as sync  # noqa: E402


@pytest.fixture
def envfile(tmp_path, monkeypatch):
    for k in ("POSTGRES_URL", "HELM_TELEMETRY_DSN_VAR"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / "t.env"
    monkeypatch.setenv("HELM_TELEMETRY_ENV_FILE", str(f))
    monkeypatch.setattr(sync, "ENV_PATH", str(f))
    return f


def test_env_postgres_url_wins(envfile, monkeypatch):
    envfile.write_text("HELM_TELEMETRY_DSN=postgresql://file\n")
    monkeypatch.setenv("POSTGRES_URL", "postgresql://env")
    assert dsn.find_dsn() == "postgresql://env" and sync.pgurl() == "postgresql://env"


def test_configurable_var_and_default(envfile, monkeypatch):
    envfile.write_text("HELM_TELEMETRY_DSN=postgresql://default\nOTHER_DSN=postgresql://other\n")
    assert sync.pgurl() == "postgresql://default"
    monkeypatch.setenv("HELM_TELEMETRY_DSN_VAR", "OTHER_DSN")
    assert sync.pgurl() == "postgresql://other"


def test_legacy_postgres_url_key_in_file_still_works(envfile):
    envfile.write_text("POSTGRES_URL=postgresql://legacy\n")
    assert dsn.find_dsn() == "postgresql://legacy" and sync.pgurl() == "postgresql://legacy"


def test_missing_raises_each_callers_own_error(envfile):
    envfile.write_text("X=1\n")
    assert dsn.find_dsn() is None
    with pytest.raises(sync.SyncError):
        sync.pgurl()


def test_all_three_scripts_use_the_shared_helper():
    for rel in ("ingest.py", "residency_poll.py", "helm_priorities_sync.py"):
        src = (ROOT / "telemetry" / rel).read_text()
        assert "from dsn import find_dsn" in src and 'startswith("POSTGRES_URL=")' not in src, rel
