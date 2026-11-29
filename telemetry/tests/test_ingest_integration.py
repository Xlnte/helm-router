"""Real PostgreSQL containment tests. Requires an explicitly isolated test DSN.

THS126_TEST_DSN must point to database ths126_test on a non-production port.
The helm tables are built from the TRACKED sql/ files (HELM-428), applied in numeric order, so DDL
drift between ingest.py and the shipped schema fails here: 002, 003_lounge, 005, 006. Not applied: 001
(SQLite monitor schema), 004 (needs -v schema= and the outbound tables), *_role (needs a superuser), *_down.
Never point this suite at a live application database: it recreates helm.
"""
import json
import os
from pathlib import Path
import sys

import psycopg2
import psycopg2.extras
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ingest

DSN = os.environ.get('THS126_TEST_DSN')
_SQL = Path(__file__).resolve().parent.parent.parent / 'sql'
TRACKED_SQL = [_SQL / n for n in ('002_bench_runs.sql', '003_lounge.sql', '005_route_events.sql', '006_telemetry_tables.sql')]
pytestmark = pytest.mark.skipif(not DSN, reason='isolated PostgreSQL DSN required')


def event(**kw):
    return {'ts': '2026-09-10T00:00:00Z', 'event': 'route', **kw}


@pytest.fixture
def db(tmp_path, monkeypatch):
    c = psycopg2.connect(DSN)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute('SELECT current_database(), current_setting(\'port\')')
        assert cur.fetchone() == ('ths126_test', '55426'), 'refuse non-isolated target'
        cur.execute('DROP SCHEMA IF EXISTS helm CASCADE')
        for f in TRACKED_SQL:
            cur.execute(f.read_text())
    log = tmp_path / 'events.jsonl'
    log.touch()
    monkeypatch.setattr(ingest, 'LOG', str(log))
    monkeypatch.setenv('POSTGRES_URL', DSN)
    monkeypatch.setenv('HELM_BENCH_RUNS_KEEP', '5000')
    yield c, log
    c.close()


def write(log, *events):
    with log.open('ab') as f:
        for e in events:
            f.write((json.dumps(e, ensure_ascii=False) + '\n').encode())
    return log.stat().st_size


def scalar(c, sql):
    with c.cursor() as cur:
        cur.execute(sql)
        return cur.fetchone()[0]


def offset(c):
    return scalar(c, "SELECT COALESCE((SELECT byte_offset FROM helm.ingest_state WHERE source='route.jsonl'),0)")


def fault(c, table, code, condition='TRUE'):
    # A server-raised SQLSTATE exercises psycopg2's actual exception hierarchy.
    with c.cursor() as cur:
        cur.execute(f"""CREATE FUNCTION helm.test_fault() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF {condition} THEN RAISE EXCEPTION 'synthetic containment fault' USING ERRCODE='{code}'; END IF;
            RETURN NEW; END $$;
            CREATE TRIGGER test_fault BEFORE INSERT ON helm.{table}
            FOR EACH ROW EXECUTE FUNCTION helm.test_fault()""")


def test_poison_and_utf8_checkpoint(db):
    c, log = db
    size = write(log, event(agent_id='中文'), event(ts='banana'), event(agent_id='good'))
    assert ingest.ingest() == (2, 1)
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') == 2
    assert offset(c) == size
    assert ingest.ingest() == (0, 0)
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') == 2


@pytest.mark.parametrize('code', ['53100', '53200', '42P01', '42703', '42501', '57014', '40001', '40P01', '23503'])
def test_systemic_bulk_failure_aborts_without_row_retry(db, code, monkeypatch):
    c, log = db
    fault(c, 'route_events', code)
    write(log, *[event() for _ in range(150)])
    calls = []
    real = psycopg2.extras.execute_values
    def execute(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(ingest.psycopg2.extras, 'execute_values', execute)
    with pytest.raises(psycopg2.Error) as exc:
        ingest.ingest()
    assert exc.value.pgcode == code
    assert len(calls) == 1 and offset(c) == 0
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') == 0


def test_systemic_error_during_row_isolation_aborts(db):
    c, log = db
    # Bulk cast fails on banana before triggers. Fallback reaches the fault on
    # the following valid row and must roll back the earlier good row as well.
    fault(c, 'route_events', '53100', "NEW.agent_id = 'systemic'")
    write(log, event(agent_id='good'), event(ts='banana'), event(agent_id='systemic'))
    with pytest.raises(psycopg2.errors.DiskFull):
        ingest.ingest()
    assert offset(c) == 0 and scalar(c, 'SELECT count(*) FROM helm.route_events') == 0


def bench(**kw):
    return event(event='helm_isolation_run', run_id='run1', models_declared=['a'], **kw)


def test_systemic_model_failure_rolls_back_all_tables(db):
    c, log = db
    fault(c, 'bench_run_models', '53100')
    write(log, event(), bench())
    with pytest.raises(psycopg2.errors.DiskFull):
        ingest.ingest()
    assert offset(c) == 0
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') == 0
    assert scalar(c, 'SELECT count(*) FROM helm.bench_runs') == 0


@pytest.mark.parametrize('missing', ['both', 'child', 'index'])
def test_schema_preflight_and_existing_migration(db, missing):
    c, log = db
    with c.cursor() as cur:
        if missing == 'both':
            cur.execute('DROP TABLE helm.bench_run_models; DROP TABLE helm.bench_runs')
        elif missing == 'child':
            cur.execute('DROP TABLE helm.bench_run_models')
        else:
            cur.execute('DROP INDEX helm.bench_runs_run_id_idx')
    size = write(log, event(), bench())
    with pytest.raises((psycopg2.errors.UndefinedTable, RuntimeError)):
        ingest.ingest()
    assert offset(c) == 0 and scalar(c, 'SELECT count(*) FROM helm.route_events') == 0
    with c.cursor() as cur:
        migration = TRACKED_SQL[0].read_text()
        cur.execute(migration)
        cur.execute(migration)
    assert ingest.ingest() == (2, 0)
    assert offset(c) == size
    assert scalar(c, 'SELECT count(*) FROM helm.bench_runs') == 1
    assert scalar(c, 'SELECT count(*) FROM helm.bench_run_models') == 1


def test_record_bound_and_previous_commit_survives_next_failure(db):
    c, log = db
    write(log, *[event(agent_id=str(i)) for i in range(1005)])
    assert ingest.ingest() == (1000, 0)
    committed = offset(c)
    assert 0 < committed < log.stat().st_size
    fault(c, 'route_events', '53100')
    with pytest.raises(psycopg2.errors.DiskFull):
        ingest.ingest()
    assert offset(c) == committed
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') == 1000
    with c.cursor() as cur:
        cur.execute('DROP TRIGGER test_fault ON helm.route_events')
    assert ingest.ingest() == (5, 0)
    assert offset(c) == log.stat().st_size


def test_byte_bound(db, monkeypatch):
    c, log = db
    monkeypatch.setattr(ingest, 'MAX_BYTES', 400)
    write(log, *[event(agent_id='x'*40) for _ in range(10)])
    ingest.ingest()
    assert 0 < offset(c) <= 400
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') < 10


def test_partial_tail_is_not_checkpointed(db):
    c, log = db
    size = write(log, event())
    tail = json.dumps(event(agent_id='later')).encode()
    with log.open('ab') as f:
        f.write(tail)
    assert ingest.ingest() == (1, 0)
    assert offset(c) == size
    with log.open('ab') as f:
        f.write(b'\n')
    assert ingest.ingest() == (1, 0)
    assert offset(c) == log.stat().st_size


def state(c, name):
    return scalar(c, f"SELECT (SELECT byte_offset FROM helm.ingest_state WHERE source='route.jsonl#{name}')")


def test_oversized_record_is_skipped_and_counted(db):
    # HELM-142: an oversized record no longer halts ingest forever.
    c, log = db
    size = write(log, event(), event(agent_id='x' * ingest.MAX_LINE_BYTES), event())
    assert ingest.ingest() == (2, 0)
    assert offset(c) == size
    assert state(c, 'record_oversize_skipped') == 1


def test_excessive_fanout_is_skipped_and_counted(db):
    c, log = db
    b = bench()
    b['models_declared'] = list(map(str, range(1001)))
    size = write(log, b, event())
    assert ingest.ingest() == (1, 0)
    assert offset(c) == size
    assert scalar(c, 'SELECT count(*) FROM helm.bench_runs') == 0
    assert state(c, 'model_fanout_skipped') == 1


def copytruncate(log):
    rotated = Path(str(log) + '.1')
    rotated.write_bytes(log.read_bytes())
    with log.open('r+b') as f:
        f.truncate(0)
    return rotated


def test_copytruncate_rotation_drains_tail_once_and_resets(db):
    c, log = db
    write(log, event(agent_id='old'))
    assert ingest.ingest() == (1, 0)
    write(log, event(agent_id='tail1'), event(agent_id='tail2'))
    copytruncate(log)
    size = write(log, event(agent_id='new'))
    assert ingest.ingest() == (2, 0)
    assert offset(c) == 0 and state(c, 'rotation_recovered') == 1
    assert ingest.ingest() == (1, 0)
    assert offset(c) == size
    assert ingest.ingest() == (0, 0)
    assert scalar(c, "SELECT count(*) FROM helm.route_events") == 4


def test_copytruncate_without_rotated_file_resets_and_alarms(db):
    c, log = db
    write(log, event(agent_id='old'))
    assert ingest.ingest() == (1, 0)
    copytruncate(log).unlink()
    size = write(log, event(agent_id='new'))
    with pytest.raises(ingest.RotationDataLoss):
        ingest.ingest()
    assert offset(c) == 0 and state(c, 'rotation_tail_lost') == 1
    assert ingest.ingest() == (1, 0)
    assert offset(c) == size


def test_concurrent_writer_excluded(db):
    c, log = db
    write(log, event())
    with c.cursor() as cur:
        cur.execute('SELECT pg_advisory_lock(%s,%s)', ingest.WRITER_LOCK)
    assert ingest.ingest() == (0, 0)
    assert offset(c) == 0
    with c.cursor() as cur:
        cur.execute('SELECT pg_advisory_unlock(%s,%s)', ingest.WRITER_LOCK)
    assert ingest.ingest() == (1, 0)


def test_unknown_python_failure_aborts(db, monkeypatch):
    c, log = db
    write(log, event())
    def fail(*args, **kwargs):
        raise ValueError('unexpected adaptation failure')
    monkeypatch.setattr(ingest.psycopg2.extras, 'execute_values', fail)
    with pytest.raises(ValueError):
        ingest.ingest()
    assert offset(c) == 0


def test_complete_invalid_lines_count_toward_record_bound(db):
    c, log = db
    log.write_bytes(b'[]\n' * 1000)
    write(log, event())
    assert ingest.ingest() == (0, 0)
    assert offset(c) == 3000
    assert ingest.ingest() == (1, 0)


def test_incompatible_column_type_fails_before_skipping_input(db):
    c, log = db
    with c.cursor() as cur:
        cur.execute('ALTER TABLE helm.bench_runs ALTER COLUMN ts TYPE integer USING 1')
    write(log, event())
    with pytest.raises(RuntimeError, match='column types'):
        ingest.ingest()
    assert offset(c) == 0


def test_missing_child_foreign_key_fails_preflight(db):
    c, log = db
    with c.cursor() as cur:
        cur.execute('ALTER TABLE helm.bench_run_models DROP CONSTRAINT bench_run_models_run_pk_fkey')
    write(log, event())
    with pytest.raises(RuntimeError, match='foreign key'):
        ingest.ingest()
    assert offset(c) == 0


def test_all_poison_rows_release_savepoints(db):
    c, log = db
    tx = psycopg2.connect(DSN)
    try:
        with tx.cursor() as cur:
            n, skipped = ingest.insert_batch(cur, 'helm.pressure_samples',
                'INSERT INTO helm.pressure_samples (ts) VALUES %s', '(%s)', [('banana',)] * 100)
            assert (n, skipped) == (0, 100)
            with pytest.raises(psycopg2.errors.InvalidSavepointSpecification):
                cur.execute('ROLLBACK TO SAVEPOINT ingest_row')
        tx.rollback()
        with tx.cursor() as cur:
            ingest.insert_batch(cur, 'helm.pressure_samples',
                'INSERT INTO helm.pressure_samples (ts) VALUES %s', '(%s)', [('banana',)])
            with pytest.raises(psycopg2.errors.InvalidSavepointSpecification):
                cur.execute('ROLLBACK TO SAVEPOINT ingest_batch')
    finally:
        tx.rollback()
        tx.close()


def test_duplicate_benchmark_run_has_one_parent_and_replaced_children(db):
    c, log = db
    write(log, bench(), bench())
    assert ingest.ingest() == (2, 0)  # accepted attempts, not inserted row count
    assert scalar(c, 'SELECT count(*) FROM helm.bench_runs') == 1
    assert scalar(c, 'SELECT count(*) FROM helm.bench_run_models') == 1


def test_commit_failure_leaves_checkpoint_and_rows_unchanged(db, monkeypatch):
    c, log = db
    write(log, event())
    original = ingest.psycopg2.connect
    class FailCommit:
        def __init__(self, conn): self.conn = conn
        def __getattr__(self, key): return getattr(self.conn, key)
        def commit(self): raise psycopg2.OperationalError('synthetic connection lost before commit')
    monkeypatch.setattr(ingest.psycopg2, 'connect', lambda *a, **kw: FailCommit(original(*a, **kw)))
    with pytest.raises(psycopg2.OperationalError):
        ingest.ingest()
    assert offset(c) == 0 and scalar(c, 'SELECT count(*) FROM helm.route_events') == 0


def test_lost_commit_ack_restart_reads_durable_checkpoint(db, monkeypatch):
    c, log = db
    size = write(log, event())
    original = ingest.psycopg2.connect
    class LostAck:
        def __init__(self, conn): self.conn = conn
        def __getattr__(self, key): return getattr(self.conn, key)
        def commit(self):
            self.conn.commit()
            raise psycopg2.OperationalError('synthetic lost acknowledgement after commit')
    monkeypatch.setattr(ingest.psycopg2, 'connect', lambda *a, **kw: LostAck(original(*a, **kw)))
    with pytest.raises(psycopg2.OperationalError):
        ingest.ingest()
    monkeypatch.setattr(ingest.psycopg2, 'connect', original)
    assert offset(c) == size
    assert ingest.ingest() == (0, 0)
    assert scalar(c, 'SELECT count(*) FROM helm.route_events') == 1


def test_cumulative_model_bound_commits_prefix_and_resumes(db):
    c, log = db
    first, second = bench(), bench()
    first['models_declared'] = second['models_declared'] = list(map(str, range(600)))
    second['run_id'] = 'run2'
    boundary = write(log, first)
    end = write(log, second)
    assert ingest.ingest() == (1, 0)
    assert offset(c) == boundary
    assert scalar(c, 'SELECT count(*) FROM helm.bench_run_models') == 600
    assert ingest.ingest() == (1, 0)
    assert offset(c) == end
    assert scalar(c, 'SELECT count(*) FROM helm.bench_run_models') == 1200
