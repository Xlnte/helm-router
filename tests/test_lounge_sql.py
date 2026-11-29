"""R2 S-13: shape of the lounge migration files (no database is touched)."""
import re
from pathlib import Path

_SQL = Path(__file__).resolve().parent.parent / "sql"
_FILES = ("003_lounge.sql", "003_lounge_down.sql", "003_lounge_role.sql", "003_lounge_role_down.sql")


def _code(name):
    """File text without `--` comments (what psql actually executes)."""
    return "\n".join(re.sub(r"--.*$", "", ln) for ln in (_SQL / name).read_text().splitlines())


def test_lounge_sql_files_shape():
    up = _code("003_lounge.sql")
    for stmt in re.findall(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:UNIQUE\s+)?(TABLE|VIEW|INDEX)\b([^\n(]*)", up):
        kind, rest = stmt
        assert kind == "VIEW" and "OR REPLACE" in up or "IF NOT EXISTS" in rest, (kind, rest)
    objs = re.findall(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?(\S+)", up)
    assert sorted(objs) == ["helm.lounge_boots", "helm.lounge_minutes", "helm.lounge_passengers", "helm.lounge_passengers_v"]
    assert all(o.startswith("helm.lounge_") for o in objs)
    for name in _FILES:                                             # no transaction control, no credential, anywhere
        text = (_SQL / name).read_text()
        assert not re.search(r"(?im)^\s*(BEGIN|COMMIT|START\s+TRANSACTION)\s*;", _code(name)), name
        assert "password" not in text.lower(), name
    down = _code("003_lounge_down.sql")
    assert re.findall(r"DROP\s+(VIEW|TABLE)\s+IF\s+EXISTS\s+(\S+);", down) == [
        ("VIEW", "helm.lounge_passengers_v"), ("TABLE", "helm.lounge_passengers"),
        ("TABLE", "helm.lounge_minutes"), ("TABLE", "helm.lounge_boots")]


def test_lounge_role_files_grant_usage_on_no_schema_but_helm():
    """D17 (HELM-408): the public role files carry no deployment-specific schema grant; only `helm`."""
    up, down = _code("003_lounge_role.sql"), _code("003_lounge_role_down.sql")
    for text in (up, down):
        schemas = set(re.findall(r"SCHEMA\s+(\w+)", text))
        assert schemas == {"helm"}, schemas
        assert "pg_namespace" not in text


def test_lounge_role_connect_uses_current_database():
    """D15 (HELM-408): CONNECT is granted/revoked on current_database(), not on a literal database name."""
    up, down = _code("003_lounge_role.sql"), _code("003_lounge_role_down.sql")
    assert "current_database()" in up and "GRANT CONNECT ON DATABASE %I TO helm_lounge" in up
    assert "current_database()" in down and "REVOKE CONNECT ON DATABASE %I FROM helm_lounge" in down
