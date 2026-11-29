"""R2 O-6 (brief §3.7, I8; review C-14, C-15, N-18): checked bags.

lib.helm_lounge.BagStore / bag_outcome / callback checks are tested directly; the proxy glue
(_route_core, _bags_*) is AST-extracted from helm-proxy-v2.py into namespaces with fakes. The
byte-identity test runs _handle_route from the O-4 commit (b74b30b) against the extracted
_route_core. Nothing reaches :18790, :11434, a pool or Postgres (the redirect check uses a local
throwaway HTTP server on an ephemeral port)."""
import ast
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import types
import urllib.parse
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
from lib import helm_lounge as hl  # noqa: E402
from _proxy_paths import add_proxy_paths  # noqa: E402

_SRC = _REPO / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())
_O4 = "b74b30b"


def _fn(tree, name, cls=None):
    nodes = tree.body
    if cls:
        nodes = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls).body
    return next(n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == name)


def _exec(ns, nodes):
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(ast.Module(body=list(nodes), type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102
    return ns


# ------------------------------------------------------------ _route_core golden ----

def _route_ns(log):
    calls = {}

    def dispatch(chain, body, task_id, agent_id):
        calls["dispatch"] = (list(chain), task_id, agent_id, body.get("priority"))
        return 200, {"choices": [{"message": {"content": "OK"}}]}, "LOCAL_MID", {"provider": "ollama", "model": "m"}, 1
    fake_time = types.SimpleNamespace(time=lambda: 1000.0)
    return {
        "time": fake_time, "log_line": lambda ev: log.append(dict(ev)),
        "_rv_enabled": lambda: True,
        "_validate_route_body": lambda b: ["bad field"] if "bad" in b else [],
        "_rv_hard_reject": lambda: True,
        "_apply_semantic_model_chat": lambda b: ({"error": "unknown_semantic_model"} if b.get("model") == "helm/nope"
                                                else None),
        "_live_route_apply": lambda b: None, "resolve_app_llm_access": lambda a: ["FORGE"],
        "_stage1_effective_access": lambda b, a, app, acc: (acc, {}), "_stage1_stash_effective": lambda b, e: None,
        "_resolve_priority": lambda a, p: p if p is not None else 4, "_resolve_never_cloud": lambda a, n: bool(n),
        "identify": lambda b, d: {"agent_id": b.get("agent_id", d), "id_source": "agent_id"},
        "_identity_record": lambda i, h: log.append({"identity_record": h is not None}),
        "classify": lambda t, a: "drafting", "_task_type_alias_fields": lambda t: {},  # HELM-137
        "_gpu_blocked": lambda: (False, ""),
        "pick_tier_chain": lambda *a, **k: [("LOCAL_MID", {"provider": "ollama", "model": "m"})],
        "filter_tiers_by_price": lambda c, m, p: c, "_prices": {},
        "_prepend_cloud_lane": lambda c, b, a: (c, None), "_apply_lane": lambda c, lane: (c, None),
        "_apply_priority": lambda c, p: (c, "ok"), "_dispatch_with_fallback": dispatch,
        "_extract_usage": lambda r, p, b: {"prompt": 1, "completion": 2, "estimated": False},
        "_token_estimator_name": lambda: "chars4", "_ollama_reply_fields": lambda r: {},
        "_spark_only_enabled": lambda: False, "_provider_class": lambda p, m: "LOCAL_SPARK",
        "_wr_wait_fields": lambda b: {}, "_cloud_fallback_fields": lambda b: {},   # HELM-357
        "_cloud_terminal_shape": lambda st, rs, *a, **k: (st, rs), "_gate_wait_fields": lambda b: {}, "_lounge_fields": lambda b: {},
        "_options_applied_fields": lambda b: {}, "_ollama_timeout_fields": lambda b: {},
        "_record_metric": lambda m: log.append({"metric": {k: v for k, v in m.items() if k != "ts"}}),
        "_pressure_headers": lambda: {"X-HELM-State": "GREEN"}, "_maybe_log_pressure": lambda: None,
        "_lounge_db_live_end": lambda *a, **k: False, "datetime": __import__("datetime").datetime,
        "timezone": __import__("datetime").timezone, "_calls": calls,
    }


class _Handler:
    client_address = ("127.0.0.1", 5555)

    def __init__(self):
        self.out = []

    def _reply(self, status, body):
        self.out.append(("reply", status, json.dumps(body, sort_keys=True)))

    def _reply_with_meta(self, status, body, headers):
        self.out.append(("meta", status, json.dumps(body, sort_keys=True), json.dumps(headers, sort_keys=True)))


def test_route_core_extraction_is_byte_identical():
    fixture = _REPO / "tests" / "fixtures" / "o4_handle_route.py"      # frozen copy: no dependence on git history
    old_src = fixture.read_text() if fixture.exists() else subprocess.run(
        ["git", "-C", str(_REPO), "show", f"{_O4}:helm-proxy-v2.py"], capture_output=True, text=True, check=True).stdout
    old = _fn(ast.parse(old_src), "_handle_route", cls="Handler")
    new_nodes = [_fn(_TREE, n) for n in ("_route_plain", "_route_validate", "_route_core")] + \
        [_fn(_TREE, "_handle_route", cls="Handler")]
    bodies = [{"agent_id": "a", "bad": 1, "prompt": "x"},                       # HELM-25 hard reject 400
              {"agent_id": "a", "model": "helm/nope", "prompt": "x"},           # semantic-name 400
              {"agent_id": "a", "prompt": "Say OK.", "task_id": "t-1", "priority": 2}]   # served 200 + headers
    for body in bodies:
        logs_o, logs_n = [], []
        ns_o, ns_n = _exec(_route_ns(logs_o), [old]), _exec(_route_ns(logs_n), new_nodes)
        h_o, h_n = _Handler(), _Handler()
        ns_o["_handle_route"](h_o, json.loads(json.dumps(body)), 999.0)
        ns_n["_handle_route"](h_n, json.loads(json.dumps(body)), 999.0)
        assert h_o.out == h_n.out and len(h_n.out) == 1
        assert logs_o == logs_n
        assert ns_o["_calls"] == ns_n["_calls"]
    assert h_n.out[0][0] == "meta" and h_n.out[0][1] == 200


# ------------------------------------------------------------------ proxy glue ------

_GLUE = ("_lounge_raw", "_lounge_flag", "_lounge_num", "_lounge_enabled", "_lounge_db_on", "_lounge_db_put",
         "_bags_store", "_bags_on", "_bags_disabled_body", "_bags_write_sync", "_bags_refused_ports", "_bags_allow",
         "_bags_ticket", "_bags_submit", "_bags_lookup", "_bags_http", "_bags_worker", "_bags_callback",
         "_client_gone", "_client_alive", "_strip_reserved_grant_keys")
_CONSTS = ("_LOUNGE_DEFAULTS", "_LOUNGE_DB_STATE", "_LOUNGE_DB_LOCK", "_BAGS_STATE", "_BAGS_LOCK",
           "_BAGS_OLLAMA_PORTS", "_RESERVED_GRANT_KEYS", "_REQ_LOCAL")


class _Writer:
    def __init__(self):
        self.sync, self.puts = [], []

    def write_sync(self, op):
        self.sync.append(op)
        return "db"

    def put(self, op):
        self.puts.append(op)
        return True

    def query(self, sql, params=()):
        return []


def _ns(conf=None, route_core=None):
    events = []
    ns = {"os": os, "time": time, "threading": threading, "json": json, "urllib": urllib, "socket": __import__("socket"),
          "_helm_lounge": hl, "_conf": {"HELM_BAGS_ENABLED": "true", "HELM_LOUNGE_DB_ENABLED": "true", **(conf or {})},
          "log_line": events.append, "_events": events, "_conf_bad_value": lambda k, v, d, e: d,
          "_route_validate": lambda b: None, "_apply_semantic_model_chat": lambda b: None,
          "_resolve_priority": lambda a, p: p if p is not None else 6,
          "_prio_num": lambda p, default=6: int(str(p).lstrip("P")) if p not in (None, "") else default,
          "_isolation_helm_version": lambda: "3.0", "_routes": {"tiers": {"T": {"base_url": "http://127.0.0.1:11999"}}},
          "_route_core": route_core or (lambda body, started, handler=None: (200, {"ok": True}, None)),
          "_bags_start": lambda: False}
    keep = [n for n in _TREE.body if (isinstance(n, ast.FunctionDef) and n.name in _GLUE)
            or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in _CONSTS for t in n.targets))]
    assert {n.name for n in keep if isinstance(n, ast.FunctionDef)} == set(_GLUE)
    _exec(ns, keep)
    ns["_bags_start"] = lambda: False            # tests drive the dispatcher by hand
    ns["_LOUNGE_DB_STATE"]["writer"] = ns["_w"] = _Writer()
    return ns


def test_submit_strips_reserved_keys_and_returns_202():
    post = ast.get_source_segment(_SRC.read_text(), _fn(_TREE, "do_POST", cls="Handler"))
    i_bags = post.index('"/v1/bags"')
    assert post.index("_strip_reserved_grant_keys(body)") < i_bags
    assert post.index("_apply_identity_headers(body, self.headers, path)") < i_bags
    assert post.index('body["_never_cloud_raw"]') < i_bags
    ns = _ns()
    body = {"agent_id": "helm-r2-verify", "priority": 7, "prompt": "Say OK.", "_helm_deadline": [0, "x", True],
            "_helm_passenger": {"ticket": "f" * 32}, "_paid_approved": True, "callback_url": None}
    ns["_strip_reserved_grant_keys"](body)                  # what do_POST runs first
    st, resp = ns["_bags_http"]("POST", "/v1/bags", body)
    assert st == 202 and resp["state"] == "queued" and resp["lounge"] == "P7" and resp["durability"] == "db"
    assert resp["poll_url"] == f"/v1/bags/{resp['ticket']}" and resp["position_in_lounge"] == 1
    op = ns["_w"].sync[0]
    req = op["row"]["request"]
    assert op["durable"] and op["row"]["kind"] == "bag" and op["row"]["agent_id"] == "helm-r2-verify"
    assert not ({"_helm_deadline", "_helm_passenger", "_paid_approved", "callback_url"} & set(req))
    assert [e for e in ns["_events"] if e["event"] == "bag_submitted"]


def test_submit_without_agent_id_400():
    ns = _ns()
    st, resp = ns["_bags_http"]("POST", "/v1/bags", {"prompt": "x", "user": "someone"})
    assert st == 400 and resp["error"] == "HELM_BAG_NO_AGENT_ID" and resp["error_id"] == "HELM-BAG-NO-AGENT-ID"
    assert ns["_w"].sync == []


def test_flags_off_503_with_reason():
    for conf, reason in (({"HELM_BAGS_ENABLED": "false", "HELM_LOUNGE_DB_ENABLED": "false"}, "flag_off"),
                         ({"HELM_BAGS_ENABLED": "true", "HELM_LOUNGE_DB_ENABLED": "false"}, "db_off")):
        ns = _ns(conf)
        for method, path, body in (("POST", "/v1/bags", {"agent_id": "a", "prompt": "x"}),
                                   ("GET", "/v1/bags/" + "a" * 32, None), ("DELETE", "/v1/bags/" + "a" * 32, None)):
            st, resp = ns["_bags_http"](method, path, body)
            assert (st, resp["error"], resp["reason"]) == (503, "HELM_BAGS_DISABLED", reason)
        assert ns["_w"].sync == [] and ns["_BAGS_STATE"]["store"] is None


class _Redirect(http.server.BaseHTTPRequestHandler):
    hits = []

    def do_POST(self):
        _Redirect.hits.append(self.path)
        self.send_response(302)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("case", ["empty_allow", "unlisted", "ollama_port", "helm_port", "redirect"])
def test_callback_refusals(case):
    if case == "redirect":
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Redirect)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            ns = _ns({"HELM_BAGS_CALLBACK_ALLOW": f"127.0.0.1:{port}"})
            url = f"http://127.0.0.1:{port}/cb"
            st, resp = ns["_bags_http"]("POST", "/v1/bags", {"agent_id": "a", "prompt": "x", "callback_url": url})
            assert st == 202
            t = resp["ticket"]
            b = ns["_bags_store"]().get(t)
            ns["_bags_store"]().finish(t, 200, {"ok": True})
            assert ns["_bags_callback"](t, sleep=lambda s: None) == "failed"
            assert _Redirect.hits and set(_Redirect.hits) == {"/cb"}          # 302 never followed
            assert b["callback_state"] == "failed" and b["state"] == "served"
            sent = json.loads(json.dumps(hl.callback_body(b)))
            assert "request" not in sent and sent["ticket"] == t
        finally:
            srv.shutdown()
        return
    allow = {"empty_allow": "", "unlisted": "127.0.0.1:9999", "ollama_port": "127.0.0.1:11434",
             "helm_port": "127.0.0.1:18790"}[case]
    url = {"empty_allow": "http://127.0.0.1:9999/cb", "unlisted": "http://127.0.0.1:9998/cb",
           "ollama_port": "http://127.0.0.1:11434/api", "helm_port": "http://127.0.0.1:18790/x"}[case]
    ns = _ns({"HELM_BAGS_CALLBACK_ALLOW": allow})
    st, resp = ns["_bags_http"]("POST", "/v1/bags", {"agent_id": "a", "prompt": "x", "callback_url": url})
    assert st == 400 and resp["error"] == "HELM_BAG_CALLBACK_REFUSED"
    assert resp["reason"] == {"empty_allow": "callbacks_disabled", "unlisted": "not_allowed",
                              "ollama_port": "port_refused", "helm_port": "port_refused"}[case]
    assert ns["_w"].sync == []


# ------------------------------------------------------------------- BagStore -------

def _store():
    ev, ops = [], []
    clock = [1000.0]
    s = hl.BagStore(persist=ops.append, log=ev.append, clock=lambda: clock[0], mono=lambda: clock[0])
    return s, ev, ops, clock


def _bag(s, clock, pri, ticket, dt=1.0, **kw):
    clock[0] += dt
    b = s.new_bag(ticket=ticket, agent_id="a", priority=pri, request={"prompt": "x"}, **kw)
    s.add(b)
    return b


def test_dispatcher_boards_by_priority_then_arrival_under_cap():
    s, _ev, _ops, clock = _store()
    for pri, t in ((5, "e1"), (2, "b1"), (5, "e2"), (2, "b2"), (3, "c1")):
        _bag(s, clock, pri, t)
    first = [b["ticket"] for b in s.pick(3, idle=False)]
    assert first == ["b1", "b2", "c1"]                                   # priority, then arrival
    assert [b["ticket"] for b in s.pick(3, idle=False)] == []            # cap holds while 3 in flight
    s.finish("b1", 200, {"ok": True})
    assert [b["ticket"] for b in s.pick(3, idle=False)] == ["e1"]


def test_retryable_outcome_requeues_terminal_finalises():
    s, ev, ops, clock = _store()
    b = _bag(s, clock, 4, "r1")
    s.pick(32, idle=False)
    assert s.finish("r1", 503, {"error": "helm_isolation_active"}) == "retry"   # TESTING must not finalise
    assert b["state"] == "queued" and b["attempts"] == 0 and b["not_before"] == clock[0] + hl.BAG_RETRY_BACKOFF_S
    assert s.pick(32, idle=False) == []                                  # backoff respected
    clock[0] += hl.BAG_RETRY_BACKOFF_S
    assert [x["ticket"] for x in s.pick(32, idle=False)] == ["r1"]
    assert s.finish("r1", 400, {"error": "route_validation_failed"}) == "served"
    assert b["state"] == "served" and b["error"]["error"] == "route_validation_failed" and b["response"] is None
    assert s.stats["retry_total"] == {"helm_isolation_active": 1}
    assert [e["event"] for e in ev] == ["bag_retry", "bag_served"]
    assert all(o["durable"] and o["row"]["kind"] == "bag" for o in ops)
    assert hl.bag_outcome(502, {}, has_deadline=False) == ("retry", "http_502")
    assert hl.bag_outcome(502, {}, has_deadline=True) == ("served", "error")
    assert hl.bag_outcome(504, {"error": "HELM_DEADLINE"}) == ("expired", "deadline")


def test_permanent_503_parks_after_max_retries():
    """review R-2: a deadline-less bag on a permanent 503 (lane_blocked) parks after HELM_BAGS_MAX_RETRIES
    (default 30) retry outcomes instead of retrying every 60 s forever: bag_parked once, no further pick."""
    s, ev, ops, clock = _store()
    b = _bag(s, clock, 4, "p1")
    kinds = []
    for _ in range(30):
        assert [x["ticket"] for x in s.pick(32, idle=False)] == ["p1"]
        kinds.append(s.finish("p1", 503, {"error": "lane_blocked"}))
        clock[0] += hl.BAG_RETRY_BACKOFF_S
    assert kinds == ["retry"] * 29 + ["parked"]
    assert (b["state"], b["left_reason"], b["retries"], b["response_status"]) == ("parked", "max_retries", 30, 503)
    assert b["error"] == {"error": "lane_blocked"} and s.stats["parked_total"] == 1
    parked = [e for e in ev if e["event"] == "bag_parked"]
    assert len(parked) == 1 and parked[0]["error_id"] == "HELM-BAG-PARKED"
    assert (parked[0]["reason"], parked[0]["retries"], parked[0]["status"]) == ("max_retries", 30, 503)
    assert ops[-1]["row"]["state"] == "parked" and ops[-1]["row"]["left_reason"] == "max_retries"
    clock[0] += 10 * hl.BAG_RETRY_BACKOFF_S
    assert s.pick(32, idle=False) == []                                  # never picked again
    assert s.public(b)["retries"] == 30 and s.counts()["P4"]["parked"] == 1
    # the cap is configurable (the proxy passes HELM_BAGS_MAX_RETRIES)
    s2 = hl.BagStore(log=[].append, clock=lambda: clock[0], mono=lambda: clock[0], max_retries=lambda: 2)
    b2 = s2.new_bag(ticket="q", agent_id="a", priority=5, request={})
    s2.add(b2)
    s2.pick(32, idle=False)
    assert s2.finish("q", 503, {"error": "lane_blocked"}) == "retry"
    clock[0] += hl.BAG_RETRY_BACKOFF_S
    s2.pick(32, idle=False)
    assert s2.finish("q", 503, {"error": "lane_blocked"}) == "parked"


def test_cancel_sets_client_gone_and_ends_cancelled():
    seen = {}

    def route_core(body, started, handler=None):
        seen["gone_before"] = ns["_client_gone"]()
        st, _ = ns["_bags_http"]("DELETE", "/v1/bags/" + body["_helm_passenger"]["ticket"])
        seen["delete"] = st
        seen["gone_after"] = ns["_client_gone"]()                        # the gates now see a hung-up client
        return 499, {"error": "CLIENT_GONE", "where": "thermal_gate"}, None
    ns = _ns(route_core=route_core)
    st, resp = ns["_bags_http"]("POST", "/v1/bags", {"agent_id": "a", "prompt": "x"})
    t = resp["ticket"]
    store = ns["_bags_store"]()
    store.pick(32, idle=False)
    ns["_bags_worker"](t)
    assert seen == {"gone_before": False, "delete": 200, "gone_after": True}
    assert store.get(t)["state"] == "cancelled" and ns["_client_gone"]() is False   # flag scoped to the bag thread
    st2, resp2 = ns["_bags_http"]("POST", "/v1/bags", {"agent_id": "a", "prompt": "y"})
    store.note(resp2["ticket"], "boarded")
    assert ns["_bags_http"]("DELETE", "/v1/bags/" + resp2["ticket"])[0] == 409


class _TableDB:
    """Fake Postgres for the bag rows: applies the writer's recovery SQL by identity."""

    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        db = self

        class C:
            rowcount = 0

            def execute(self, sql, params=None):
                if sql == hl.RECOVER_BAGS_SQL:
                    hit = [r for r in db.rows if r["state"] in ("queued", "held", "boarded")
                           and r["helm_boot_id"] != params[0]]
                    for r in hit:
                        r.update(state="queued", attempts=r["attempts"] + 1, helm_boot_id=params[0])
                    self.rowcount = len(hit)
                elif sql == hl.PARK_BAGS_SQL:
                    hit = [r for r in db.rows if r["state"] == "queued" and r["helm_boot_id"] == params[0]
                           and r["attempts"] > params[1]]
                    for r in hit:
                        r["state"] = "parked"
                    self.rowcount = len(hit)
                elif sql == hl.BAG_LOAD_SQL:
                    self._res = [tuple(r.get(c) for c in hl.BAG_LOAD_COLS) for r in db.rows]
                elif sql == hl.BAG_IDEM_SQL:
                    self._res = []
                else:
                    self.rowcount = 0

            def fetchall(self):
                return self._res
        return C()

    def commit(self):
        pass


def test_restart_requeue_then_park_after_three():
    rows = [{"ticket": "a" * 32, "state": "boarded", "priority": 5, "agent_id": "a", "request": {"prompt": "x"},
             "arrived_epoch": 1.0, "deadline_epoch": None, "attempts": 0, "callback_url": None, "callback_state": None,
             "idempotency_key": None, "response_status": None, "response": None, "error": None,
             "helm_boot_id": "boot-0"}]
    db = _TableDB(rows)
    for n in range(1, 5):                                                # four restarts while it was boarded
        boot = f"boot-{n}"
        events = []
        w = hl.LoungeWriter(boot_id=boot, pool_factory=lambda: None, execute_values=None, spool_path="/nonexistent/x",
                            log=events.append)
        w._replay = lambda conn: 0
        store = hl.BagStore(log=events.append)
        w.post_boot = lambda conn, store=store, boot=boot: store.load(
            [dict(zip(hl.BAG_LOAD_COLS, r)) for r in (lambda c: (c.execute(hl.BAG_LOAD_SQL), c.fetchall())[1])(
                conn.cursor())], boot_id=boot, max_attempts=3)
        w._boot(db)
        b = store.get("a" * 32)
        if n <= 3:
            assert (b["state"], b["attempts"]) == ("queued", n)
            rows[0]["state"] = "boarded"                                 # boarded again when HELM restarts
        else:
            assert (b["state"], b["attempts"]) == ("parked", 4)
            assert [e for e in events if e["event"] == "bag_parked"][0]["error_id"] == "HELM-BAG-PARKED"
            assert store.pick(32, idle=True) == []                       # never looped


def test_p7_bag_boards_only_when_idle_one_at_a_time():
    s, _ev, _ops, clock = _store()
    for t in ("p7a", "p7b", "p7c"):
        _bag(s, clock, 7, t)
    _bag(s, clock, 3, "p3")
    assert [b["ticket"] for b in s.pick(32, idle=False)] == ["p3"]       # busy box: P7 waits
    assert [b["ticket"] for b in s.pick(32, idle=True)] == ["p7a"]       # idle: exactly one
    assert s.pick(32, idle=True) == []                                   # one P7 in flight at a time
    s.finish("p7a", 200, {"ok": True})
    assert [b["ticket"] for b in s.pick(32, idle=True)] == ["p7b"]
    assert [b["ticket"] for b in s.pick(32, idle=True, p7_idle_only=False)] == ["p7c"]   # flag off = today's ranking


def test_idempotency_key_reuse_409():
    ns = _ns()
    body = {"agent_id": "a", "prompt": "x", "idempotency_key": "job-42"}
    st1, r1 = ns["_bags_http"]("POST", "/v1/bags", dict(body))
    st2, r2 = ns["_bags_http"]("POST", "/v1/bags", dict(body))
    st3, r3 = ns["_bags_http"]("POST", "/v1/bags", {**body, "agent_id": "b"})   # unique per agent_id
    assert (st1, st2, st3) == (202, 409, 202)
    assert r2["ticket"] == r1["ticket"] and r2["error"] == "HELM_BAG_IDEMPOTENCY_REUSED"
    assert ns["_w"].sync[0]["row"]["idempotency_key"] == "job-42" and len(ns["_w"].sync) == 2
