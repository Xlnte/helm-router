"""HELM-413 (review F1): the legacy POSTGRES_URL= fallback in telemetry/dsn.py warns on stderr, names the keys, never the value."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "telemetry"))
import dsn  # noqa: E402

SECRET = "postgresql://u:s3cretpw@db/x"


def test_fallback_warns_with_key_names_and_no_dsn(tmp_path, monkeypatch, capsys):
    f = tmp_path / "t.env"
    f.write_text(f"POSTGRES_URL={SECRET}\n")
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.setenv("HELM_TELEMETRY_DSN_VAR", "HELM_TELEMETRY_DSN")
    assert dsn.find_dsn(str(f)) == SECRET
    err = capsys.readouterr().err
    assert "HELM_TELEMETRY_DSN" in err and "POSTGRES_URL" in err
    assert "s3cretpw" not in err and "postgresql://" not in err


def test_configured_key_present_is_silent(tmp_path, monkeypatch, capsys):
    f = tmp_path / "t.env"
    f.write_text(f"HELM_TELEMETRY_DSN={SECRET}\n")
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.setenv("HELM_TELEMETRY_DSN_VAR", "HELM_TELEMETRY_DSN")
    assert dsn.find_dsn(str(f)) == SECRET
    assert capsys.readouterr().err == ""
