"""HELM-328: sql/005_route_events.sql defines everything telemetry/ingest.py writes (no database is touched)."""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "sql" / "005_route_events.sql"
_DOWN = _ROOT / "sql" / "005_route_events_down.sql"

# Schema-only dump of the live table (index names and definitions verbatim).
_DUMP_INDEXES = {
    "route_events_class_idx": "USING btree (classification)",
    "route_events_model_idx": "USING btree (model)",
    "route_events_routable_ts_idx": "USING btree (ts DESC) WHERE (event = ANY (ARRAY['route'::text, 'legacy_route'::text]))",
    "route_events_tier_idx": "USING btree (tier)",
    "route_events_ts_idx": "USING btree (ts DESC)",
}
_DUMP_COLUMNS = {
    "id": "bigint NOT NULL", "ts": "timestamp with time zone NOT NULL", "event": "text", "classification": "text",
    "tier": "text", "model": "text", "agent_id": "text", "priority": "integer", "status": "integer",
    "gpu_blocked": "boolean", "latency_ms": "numeric", "tokens_prompt": "integer", "tokens_completion": "integer",
    "source_ip": "text", "raw": "jsonb",
}


def _code(path):
    return "\n".join(re.sub(r"--.*$", "", ln) for ln in path.read_text().splitlines())


def _ingest_columns():
    m = re.search(r'\("route_events",\s*"([^"]+)"\)', (_ROOT / "telemetry" / "ingest.py").read_text())
    assert m, "ingest.py no longer lists route_events columns"
    return m.group(1).split(",")


def _table_body():
    m = re.search(r"CREATE TABLE IF NOT EXISTS helm\.route_events \((.*?)\n\);", _code(_UP), re.S)
    assert m
    return m.group(1)


def test_every_ingest_column_is_defined():
    body = _table_body()
    defined = set(re.findall(r"^\s*(\w+)\s", body, re.M))
    assert set(_ingest_columns()) <= defined, set(_ingest_columns()) - defined


def _assert_columns(body, dump_columns):
    """Shared by the 005 and 006 tests: every column's type + NOT NULL equals the dump, and no extra column exists."""
    for col, typ in dump_columns.items():
        m = re.search(rf"^\s*{col}\s+([^,\n]*?)(?:\s+DEFAULT [^,\n]*)?,?\s*$", body, re.M)
        assert m and m.group(1).strip() == typ, (col, m and m.group(1))
    assert len(re.findall(r"^\s*\w+\s+(?:bigint|timestamp|text|integer|boolean|numeric|jsonb)", body, re.M)) == len(dump_columns)


def test_columns_match_dump():
    body = _table_body()
    _assert_columns(body, _DUMP_COLUMNS)
    assert "DEFAULT nextval('helm.route_events_id_seq'::regclass)" in body
    assert "CONSTRAINT route_events_pkey PRIMARY KEY (id)" in body


def test_indexes_match_dump_and_are_idempotent():
    up = _code(_UP)
    found = dict(re.findall(r"CREATE INDEX IF NOT EXISTS (\w+) ON helm\.route_events ([^;]+);", up))
    assert found == _DUMP_INDEXES
    assert not re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?!IF NOT EXISTS)", up)
    assert "CREATE SEQUENCE IF NOT EXISTS helm.route_events_id_seq" in up
    assert "ALTER SEQUENCE helm.route_events_id_seq OWNED BY helm.route_events.id" in up


def test_no_owner_role_or_transaction_control():
    for p in (_UP, _DOWN):
        code = _code(p)
        assert not re.search(r"(?i)\b(OWNER TO|GRANT|REVOKE|CREATE ROLE|password)\b", code), p
        assert not re.search(r"(?im)^\s*(BEGIN|COMMIT)\s*;", code), p


def test_down_drops_table():
    assert "DROP TABLE IF EXISTS helm.route_events;" in _code(_DOWN)


# ---- sql/006: the four remaining telemetry tables (dump columns verbatim) ----
_T6 = _ROOT / "sql" / "006_telemetry_tables.sql"
_T6_COLS = {
    "eviction_events": {"id": "bigint NOT NULL", "ts": "timestamp with time zone NOT NULL", "victim_model": "text",
                        "bytes_freed": "bigint", "reason": "text", "drained": "boolean", "for_model": "text", "raw": "jsonb"},
    "pressure_samples": {"id": "bigint NOT NULL", "ts": "timestamp with time zone NOT NULL", "state": "text",
                         "gpu_util": "numeric", "inflight": "integer", "raw": "jsonb"},
    "residency_snapshots": {"id": "bigint NOT NULL", "ts": "timestamp with time zone NOT NULL", "model": "text",
                            "size_mb": "numeric", "context": "integer", "processor": "text", "keep_alive": "text",
                            "raw": "jsonb"},
    "ingest_state": {"source": "text NOT NULL", "byte_offset": "bigint NOT NULL", "updated_at": "timestamp with time zone"},
}
_T6_SEQ = ("eviction_events", "pressure_samples", "residency_snapshots")   # id fed by helm.<t>_id_seq
_T6_IDX = {"eviction_ts_idx": ("eviction_events", "ts DESC"), "pressure_ts_idx": ("pressure_samples", "ts DESC"),
           "residency_ts_idx": ("residency_snapshots", "ts DESC, model")}


def _t6_cols(table):
    m = re.search(rf"CREATE TABLE IF NOT EXISTS helm\.{table} \((.*?)\n\);", _code(_T6), re.S)
    assert m, table
    return re.findall(r"^\s*(\w+)\s", m.group(1), re.M)


def test_006_tables_columns_and_indexes_match_dump():
    up = _code(_T6)
    for table, cols in _T6_COLS.items():
        assert [c for c in _t6_cols(table) if c != "CONSTRAINT"] == list(cols), table   # names + order
        m = re.search(rf"CREATE TABLE IF NOT EXISTS helm\.{table} \((.*?)\n\);", up, re.S)
        _assert_columns(m.group(1), cols)                                                # types + NOT NULL
        pk = "source" if table == "ingest_state" else "id"
        assert f"CONSTRAINT {table}_pkey PRIMARY KEY ({pk})" in up, table
    for table in _T6_SEQ:
        assert f"DEFAULT nextval('helm.{table}_id_seq'::regclass)" in up, table
        assert f"CREATE SEQUENCE IF NOT EXISTS helm.{table}_id_seq" in up, table
        assert f"ALTER SEQUENCE helm.{table}_id_seq OWNED BY helm.{table}.id;" in up, table
    assert dict((i, (t, d)) for i, t, d in re.findall(r"CREATE INDEX IF NOT EXISTS (\w+) ON helm\.(\w+) USING btree \(([^)]*)\);", up)) == _T6_IDX
    assert "byte_offset bigint NOT NULL DEFAULT 0" in up and "PRIMARY KEY (source)" in up
    assert not re.search(r"(?i)\b(OWNER TO|GRANT|REVOKE|CREATE ROLE|password)\b", up)
    assert not re.search(r"(?im)^\s*(BEGIN|COMMIT)\s*;", up)
    down = _code(_ROOT / "sql" / "006_telemetry_tables_down.sql")
    for table in _T6_COLS:
        assert f"DROP TABLE IF EXISTS helm.{table};" in down


def test_every_written_telemetry_column_is_defined():
    ing = (_ROOT / "telemetry" / "ingest.py").read_text()
    for table, cols in re.findall(r'\("(\w+)",\s*"([a-z_,]+)"\)', ing):
        if table != "route_events" and table not in _T6_COLS:
            continue                                                # bench_* tables: sql/002
        defined = set(_t6_cols(table)) if table in _T6_COLS else set(_DUMP_COLUMNS)
        assert set(cols.split(",")) <= defined, (table, set(cols.split(",")) - defined)
    res = (_ROOT / "telemetry" / "residency_poll.py").read_text()
    m = re.search(r"INSERT INTO helm\.residency_snapshots \(([^)]*)\)", res)
    assert m and set(m.group(1).split(",")) <= set(_t6_cols("residency_snapshots"))


def test_every_up_file_creating_helm_objects_creates_the_schema():
    """Numeric-order apply on an empty database must not fail on a missing schema (review F2)."""
    for p in sorted((_ROOT / "sql").glob("0*.sql")):
        if p.name.endswith("_down.sql") or p.name == "001_create_tables.sql":    # 001 is SQLite
            continue
        code = _code(p)
        if re.search(r"(?i)(CREATE\s+(?:TABLE|SEQUENCE|VIEW)\s+(?:IF NOT EXISTS\s+)?helm\.)", code):
            assert "CREATE SCHEMA IF NOT EXISTS helm;" in code, p.name
