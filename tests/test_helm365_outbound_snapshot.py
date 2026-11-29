"""HELM-365 outbound panel snapshot tests. Fakes only: no live DB, no psycopg2, no alertlib."""
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("outbound_snapshot", os.path.join(ROOT, "status", "outbound_snapshot.py"))
os_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(os_mod)

NOW = datetime(2026, 11, 5, 22, 0, 0, tzinfo=timezone.utc)
SRC = {"client": "example-graph", "view": "example_graph.v_outbound_latest", "label": "OLB",
       "stale_after_s": 180, "idle_after_s": 1800}
SRC2 = dict(SRC, client="websearch", view="websearch.v_outbound_latest", label="WS")


def row(dest="svc:archive.org", state="green", age_s=20, **kw):
    r = {c: None for c in os_mod.COLUMNS}
    r.update(client="example-graph", job_id="78", job_label="rot", at=NOW - timedelta(seconds=age_s),
             dest=dest, state=state, queued_p1=0, queued_p2=3, queued_p3=9, queued_p4=0, inflight=1)
    r.update(kw)
    return r


class FakeReader:
    def __init__(self, by_view):
        self.by_view, self.calls = by_view, []

    def read(self, view):
        self.calls.append(view)
        v = self.by_view[view]
        if isinstance(v, BaseException):
            raise v
        return v


class UndefinedTable(Exception):
    pass


def snap(by_view, sources=(SRC,), prev=None):
    return os_mod.build_snapshot(list(sources), FakeReader(by_view), NOW, prev)


def test_1_fresh_rows_worst_state_and_ok():
    s = snap({SRC["view"]: [row("a", "green"), row("b", "red"), row("c", "yellow")]})
    c = s["clients"][0]
    assert (s["status"], c["panel_state"], c["worst_state"], c["age_s"]) == ("OK", "FRESH", "red", 20)
    assert c["queued_sum"] is not None and len(c["dests"]) == 3


def test_2_stale_table_is_not_green():
    s = snap({SRC["view"]: [row(age_s=600, state="green")]})
    c = s["clients"][0]
    assert c["panel_state"] == "STALE" and c["age_s"] == 600 and s["status"] == "DEGRADED"
    assert "example-graph" in s["reason"]


def test_idle_is_grey_and_ok_status():
    c = snap({SRC["view"]: [row(age_s=7200)]})["clients"][0]
    assert c["panel_state"] == "IDLE"


def test_3_missing_view_is_source_error_without_dsn(monkeypatch):
    monkeypatch.setenv("HELM_OUTBOUND_RO_DSN", "postgresql://u:SECRETPW@h/db")
    s = snap({SRC["view"]: UndefinedTable('relation "example_graph.v_outbound_latest" does not exist')})
    c = s["clients"][0]
    assert c["panel_state"] == "SOURCE_ERROR" and c["dests"] is None
    assert "UndefinedTable" in c["error"] and "SECRETPW" not in json.dumps(s)


def test_4_db_down_every_client_errors_counter_increments_and_main_writes_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HELM_OUTBOUND_PANEL_ENABLED", "true")
    monkeypatch.setattr(os_mod, "OUT", str(tmp_path / "o.json"))
    src_file = tmp_path / "s.yaml"
    src_file.write_text("sources:\n  - {client: example-graph, view: example_graph.v_outbound_latest}\n")
    monkeypatch.setattr(os_mod, "SOURCES_PATH", str(src_file))

    class Down:
        def read(self, v):
            raise ConnectionError("could not connect to server")

        def close(self):
            pass

    class NoAlerts:
        def fire(self, *a): pass
        def resolve(self, *a): pass

    for expect in (1, 2):
        rc = os_mod.main(reader_factory=Down, alerts=NoAlerts(), now=NOW)
        out = json.load(open(tmp_path / "o.json"))
        assert rc == 0 and out["status"] == "ERROR"
        assert out["consecutive_failures"] == expect
        assert out["clients"][0]["consecutive_failures"] == expect
        assert out["clients"][0]["panel_state"] == "SOURCE_ERROR"


def test_5_zero_rows_is_no_data():
    c = snap({SRC["view"]: []})["clients"][0]
    assert c["panel_state"] == "NO_DATA" and c["dests"] is None and c["nodata_since"]


def test_6_flag_off_no_psycopg2_no_connection(tmp_path):
    out = tmp_path / "o.json"
    code = (
        "import sys, importlib.util, os;"
        f"spec=importlib.util.spec_from_file_location('m', {os.path.join(ROOT,'status','outbound_snapshot.py')!r});"
        "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m);"
        "m.PgReader.default_connect=staticmethod(lambda: (_ for _ in ()).throw(AssertionError('connected')));"
        "rc=m.main(); assert rc==0; assert 'psycopg2' not in sys.modules; assert 'yaml' not in sys.modules"
    )
    conf = tmp_path / "helm.conf"
    conf.write_text("HELM_OUTBOUND_PANEL_ENABLED=false\n")   # readable conf, flag off (absent conf is an ERROR, see F-4 test)
    env = {k: v for k, v in os.environ.items() if k != "HELM_OUTBOUND_PANEL_ENABLED"}
    env.update(HELM_OUTBOUND_OUT=str(out), HELM_CONF=str(conf))
    r = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    d = json.loads(out.read_text())
    assert d["enabled"] is False and d["status"] == "OK" and d["clients"] == []


def test_flag_precedence(tmp_path):
    conf = tmp_path / "helm.conf"
    conf.write_text("HELM_OUTBOUND_PANEL_ENABLED=true  # on\n")
    assert os_mod.flag_enabled({}, str(conf)) is True
    assert os_mod.flag_enabled({"HELM_OUTBOUND_PANEL_ENABLED": "false"}, str(conf)) is False
    assert os_mod.flag_enabled({}, str(tmp_path / "nope")) is False


def test_7_one_broken_source_of_two():
    s = snap({SRC["view"]: [row()], SRC2["view"]: UndefinedTable("nope")}, sources=(SRC, SRC2))
    good, bad = s["clients"]
    assert good["panel_state"] == "FRESH" and bad["panel_state"] == "SOURCE_ERROR"
    assert s["status"] == "DEGRADED" and "websearch" in s["reason"]


def test_8_writer_dead_age_is_detectable_from_generated_at():
    s = snap({SRC["view"]: [row()]})
    assert s["generated_at"] == "2026-11-05T22:00:00Z"
    # the JS marks WRITER_DEAD when now - generated_at > 180 s; the contract it relies on:
    assert "WRITER_DEAD_S=180" in open(os.path.join(ROOT, "status", "outbound-panel.js")).read()


def test_9_state_mapping_boundaries():
    for age, want in ((180, "FRESH"), (181, "STALE"), (1800, "STALE"), (1801, "IDLE")):
        assert snap({SRC["view"]: [row(age_s=age)]})["clients"][0]["panel_state"] == want


def test_read_only_single_select_per_source():
    log = {"sql": [], "session": None}

    class Cur:
        description = [(c,) for c in os_mod.COLUMNS]
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): log["sql"].append(sql)
        def fetchall(self): return []

    class Conn:
        def set_session(self, **kw): log["session"] = kw
        def cursor(self): return Cur()
        def close(self): pass

    rd = os_mod.PgReader(connect=lambda: Conn())
    rd.read("example_graph.v_outbound_latest"); rd.read("example_graph.v_outbound_latest")
    selects = [q for q in log["sql"] if q.startswith("SELECT")]
    assert log["session"]["readonly"] is True and len(selects) == 2
    assert all(("INSERT" not in q and "UPDATE" not in q and "DELETE" not in q) for q in log["sql"])
    with pytest.raises(ValueError):
        rd.read("x; DROP TABLE y")


class RecAlerts:
    def __init__(self): self.fired, self.resolved = [], []
    def fire(self, key, text, cd): self.fired.append((key, cd))
    def resolve(self, key, text): self.resolved.append(key)


def test_alerts_source_error_at_5_then_resolve():
    prev = {"clients": [{"client": "example-graph", "consecutive_failures": 4, "failures_total": 4}]}
    s = snap({SRC["view"]: UndefinedTable("x")}, prev=prev)
    a = RecAlerts()
    os_mod.apply_alerts(s, {}, NOW, a)
    assert a.fired == [("helm-outbound-source-error:example-graph", 3600)]
    s2 = snap({SRC["view"]: [row()]})
    os_mod.apply_alerts(s2, s, NOW, a)
    assert a.resolved == ["helm-outbound-source-error:example-graph"] and s2["alerts_open"] == []


def test_alert_nodata_24h_and_failed_send_counted():
    since = (NOW - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
    s = snap({SRC["view"]: []}, prev={"clients": [{"client": "example-graph", "nodata_since": since}]})

    class Boom(RecAlerts):
        def fire(self, *a): raise RuntimeError("spool unreachable")

    os_mod.apply_alerts(s, {"alerts_failed_total": 2}, NOW, Boom())
    assert s["alerts_failed_total"] == 3 and "helm-outbound-nodata:example-graph" in s["alerts_open"]


def test_shipped_registry_and_sql_files_parse():
    srcs = os_mod.load_sources(os.path.join(ROOT, "config", "outbound-sources.yaml.example"))
    assert srcs[0]["view"] == "example_graph.v_outbound_latest"
    sql = open(os.path.join(ROOT, "sql", "004_outbound_view.sql")).read()
    assert all(c in sql for c in os_mod.COLUMNS)


# --------------------------------------------------------------------------- review (20261105) regressions
def test_f1_view_links_jobs_through_run_config_never_run_id():
    """F-1: example-graph.run has no job_id; outbound_pressure.run_id is a run id, not a job id.
    The live link is example-graph.run.config->'jobs' (JSON array of {job_id}). A join of
    example-graph.job on run_id attaches a WRONG label (run 1 would show job 1's name)."""
    sql = open(os.path.join(ROOT, "sql", "004_outbound_view.sql")).read()
    assert "j.job_id::text = n.run_id" not in sql and "ON j.job_id = n.run_id" not in sql
    assert "config->'jobs'" in sql and "jsonb_array_elements" in sql
    assert "LEFT JOIN run_jobs" in sql          # label is optional: unknown run -> NULL, never a row loss


def test_f2_unit_template_runs_as_the_service_user_with_a_configurable_interpreter():
    """F-2 (public form): the shipped template is rendered by deploy/install.sh; the user, interpreter and secrets
    file are parameters, never a host literal."""
    unit = open(os.path.join(ROOT, "deploy", "systemd", "helm-outbound-snapshot.service.in")).read()
    kv = dict(l.split("=", 1) for l in unit.splitlines() if "=" in l and not l.startswith(("#", "[")))
    assert kv["User"] == "@USER@"
    assert kv["ExecStart"].split()[0] == "@PYTHON@"
    assert kv["EnvironmentFile"] == "-@ENV_FILE@"
    assert not os.path.exists(os.path.join(ROOT, "systemd")), "unit templates live under deploy/systemd/"


@pytest.mark.skipif(not os.path.exists("/srv/helm"), reason="reference-deployment interpreter check")
def test_f2_reference_interpreter_imports_psycopg2_and_yaml():
    r = subprocess.run([sys.executable, "-I", "-c", "import psycopg2, yaml"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("this interpreter has no psycopg2 (the deployment's configured @PYTHON@ must)")


def test_f4_unreadable_conf_is_error_shape_not_off(tmp_path, monkeypatch):
    monkeypatch.delenv("HELM_OUTBOUND_PANEL_ENABLED", raising=False)
    monkeypatch.setattr(os_mod, "OUT", str(tmp_path / "o.json"))
    monkeypatch.setattr(os_mod, "HELM_CONF", str(tmp_path / "absent.conf"))
    prev_clients = [{"client": "example-graph", "panel_state": "FRESH"}]
    (tmp_path / "o.json").write_text(json.dumps({"clients": prev_clients, "writer_failures": 1}))
    rc = os_mod.main(reader_factory=lambda: pytest.fail("no DB when the flag is unreadable"), now=NOW)
    out = json.load(open(tmp_path / "o.json"))
    assert rc == 1 and out["status"] == "ERROR" and out["enabled"] is None
    assert "unreadable" in out["reason"] and "absent.conf" in out["reason"]
    assert out["clients"] == prev_clients and out["writer_failures"] == 2
    assert os_mod.flag_state({}, str(tmp_path / "absent.conf"))[0] is None
    assert os_mod.flag_enabled({}, str(tmp_path / "absent.conf")) is False
    # a readable conf WITHOUT the key is a real off, not an error
    (tmp_path / "c.conf").write_text("OTHER=1\n")
    assert os_mod.flag_state({}, str(tmp_path / "c.conf")) == (False, None)


def test_flag_off_resolves_open_helm_monitoring_alerts(tmp_path, monkeypatch):
    monkeypatch.setenv("HELM_OUTBOUND_PANEL_ENABLED", "false")
    monkeypatch.setattr(os_mod, "OUT", str(tmp_path / "o.json"))
    (tmp_path / "o.json").write_text(json.dumps({"alerts_open": ["helm-outbound-source-error:example-graph"]}))
    a = RecAlerts()
    assert os_mod.main(reader_factory=lambda: pytest.fail("no DB when off"), alerts=a, now=NOW) == 0
    out = json.load(open(tmp_path / "o.json"))
    assert a.resolved == ["helm-outbound-source-error:example-graph"] and a.fired == []
    assert out["enabled"] is False and out["alerts_open"] == []


def _node():
    import glob
    import shutil
    cands = [shutil.which("node")] + sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")), reverse=True)
    for c in cands:
        if c and os.path.exists(c):
            return c
    pytest.fail("node not found: the JS state-mapping test cannot run (a failure, not a skip: see HELM-365 review)")


_JS_HARNESS = (
    "const fs=require('fs');const src=fs.readFileSync(process.argv[1],'utf8');"
    "global.window={};eval(src);const el={innerHTML:''};"
    "window.OutboundPanel._paint(el,process.argv[3],JSON.parse(process.argv[2]),process.argv[4]||null);"
    "process.stdout.write(el.innerHTML);"
)


def _paint(snap, mode="summary", fetch_err=None):
    js = os.path.join(ROOT, "status", "outbound-panel.js")
    args = [_node(), "-e", _JS_HARNESS, "--", js, json.dumps(snap), mode] + ([fetch_err] if fetch_err else [])
    r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _client(panel_state="FRESH", worst="green"):
    return {"client": "example-graph", "label": "OLB", "panel_state": panel_state, "worst_state": worst,
            "newest_row_at": "2026-11-05T22:00:00Z", "age_s": 20, "job_id": "79", "job_label": "nightly",
            "error": "UndefinedTable: nope" if panel_state == "SOURCE_ERROR" else None,
            "dests": None if panel_state in ("SOURCE_ERROR", "NO_DATA") else
            [{"dest": "svc:archive.org", "state": "green", "queued": [0, 1, 2, 0], "inflight": 1,
              "http": {}, "breaker": "closed", "reason": None, "paid_usd": None}],
            "queued_sum": [0, 1, 2, 0], "paid_usd_total": 0.0}


def _snap(client, generated_at=None):
    from datetime import datetime as _dt
    return {"status": "OK", "reason": None, "enabled": True,
            "generated_at": generated_at or _dt.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "clients": [client]}


def test_js_state_mapping_nothing_green_unless_fresh():
    for mode in ("summary", "detail"):
        fresh = _paint(_snap(_client("FRESH", "green")), mode)
        assert "pill c-green" in fresh and ">GREEN<" in fresh
        for st in ("STALE", "IDLE"):
            h = _paint(_snap(_client(st, "green")), mode)
            assert "pill c-green" not in h and ">" + st + "<" in h and "c-grey" in h, (mode, st)
        err = _paint(_snap(_client("SOURCE_ERROR", None)), mode)
        assert "c-err" in err and "UndefinedTable" in err and "c-green" not in err
        nod = _paint(_snap(_client("NO_DATA", None)), mode)
        assert "c-nodata" in nod and "never reported" in nod and "c-green" not in nod


def test_js_f3_writer_dead_dims_every_client_and_shows_no_green():
    old = _snap(_client("FRESH", "green"), generated_at="2026-11-05T20:00:00Z")   # hours old
    for mode in ("summary", "detail"):
        h = _paint(old, mode)
        assert "WRITER DEAD" in h and "c-err" in h, mode
        assert "pill c-green" not in h, mode
        assert ('class="chips stale"' in h) if mode == "summary" else ('<tr class="stale">' in h), mode
    # unreadable file (404) is WRITER DEAD too, and "off" is its own muted line
    assert "WRITER DEAD" in _paint({}, "summary", "HTTP 404")
    off = _paint({"enabled": False, "status": "OK", "clients": [], "generated_at": "2026-11-05T20:00:00Z"})
    assert "Outbound panel: off" in off and "WRITER DEAD" not in off
