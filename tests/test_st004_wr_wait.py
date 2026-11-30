"""ST-004 delivery 0: `wr_wait_ms` + `wr_admit` on every route/embed event.

 (brief §4.3, §12).

SAFETY (harness pattern of test_helm_thermal_pressure.py): the proxy module is
NEVER imported. The WaitingRoom class and the three `_wr_wait_*` helpers are
extracted from the source with `ast` and exec'd in an isolated namespace — no
port bind, no network, no config reads. The wiring tests parse the source only.

Run:  python3 -m pytest /srv/helm/tests/test_st004_wr_wait.py -q
"""
import ast
import collections
import itertools
import json
import os
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(os.environ.get("HELM_WR_SRC") or
            Path(__file__).resolve().parent.parent / "helm-proxy-v2.py")

_WANTED_FUNCS = {"_prio_num", "_wr_wait_reset", "_wr_wait_record", "_wr_wait_fields",
                 # PR #2 F-01: the two upstream forwarders, exec'd with a capturing Request
                 "_call_ollama", "_call_openrouter",
                 "_ollama_tool_calls_in",   # HELM-202: _call_ollama decodes string tool-call args
                 "_openrouter_body",        # HELM-153: _call_openrouter's clean upstream body
                 "_json_post_bearer"}       # HELM-201: _call_openrouter's HTTP block (shared with MiniMax)
_WANTED_CLASSES = {"WaitingRoom"}
_WANTED_CONSTS = {"_WR_WAIT_RECORD_FAULT_LOGGED",  # PR #2 F-02: log-once flag
                  "_WR_PAYLOAD_KEYS",              # ST-004 D2: the payload-side key tuple
                  "_UPSTREAM_INTERNAL_KEYS"}       # HELM-153

# The events the brief requires the field on (§4.3 names route/legacy_route/embed;
# legacy_generate is the third chat endpoint through the WaitingRoom and embed_fail
# is the embed event after a failed ollama call — both waited, both carry it).
_EVENTS_WITH_WAIT = {"route", "legacy_route", "legacy_generate", "embed", "embed_fail"}


def _tree():
    return ast.parse(_SRC.read_text())


def _load_namespace():
    keep = []
    for node in _tree().body:
        if ((isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS)
                or (isinstance(node, ast.ClassDef) and node.name in _WANTED_CLASSES)):
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    missing = (_WANTED_FUNCS | _WANTED_CLASSES) - got
    assert not missing, f"missing from {_SRC}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events = []
    ns = {"__name__": "helm_wr_wait_test_ns", "time": time, "threading": threading,
          "itertools": itertools, "_collections": collections, "json": json, "os": os,
          "log_line": lambda ev: events.append(dict(ev)),
          "identify": lambda b, f: {"agent_id": f},
          "_conf": {}, "_lane_timeout": lambda m: 1.0}
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent (test_helm73)
    ns["_events"] = events
    return ns


class _WireCaptured(Exception):
    """Raised by the fake urllib.request.Request so the forwarder returns the
    exact encoded wire body without any network or the post-request code."""
    def __init__(self, url, data):
        super().__init__(url)
        self.url, self.body = url, json.loads(data.decode())


class _FakeUrllib:
    class request:  # noqa: N801 — mirrors urllib.request
        @staticmethod
        def Request(url, data=None, headers=None, method=None):  # noqa: N802
            raise _WireCaptured(url, data)


def _wire_body(ns, fn, model, payload):
    ns["urllib"] = _FakeUrllib
    with pytest.raises(_WireCaptured) as cap:
        ns[fn](model, payload)
    return cap.value.body


@pytest.fixture(scope="module")
def ns():
    return _load_namespace()


def _hold_slot(room, model, priority="P5"):
    """Occupy one slot from another thread; returns the thread (already admitted)."""
    admitted = threading.Event()
    release = threading.Event()

    def _run():
        room.admit(model, priority)
        admitted.set()
        release.wait(10)
        room.release(model)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert admitted.wait(5), "holder never admitted"
    return t, release


# ---------------------------------------------------------------- helpers ----

def test_immediate_admission_is_zero_wait_and_clean(ns):
    room = ns["WaitingRoom"](cap=6, admit_timeout=5.0)
    payload = {"messages": []}
    t0 = time.monotonic()
    clean = room.admit("m", "P2")
    ns["_wr_wait_record"](payload, t0, clean)
    room.release("m")
    fields = ns["_wr_wait_fields"](payload)
    assert clean is True
    assert fields["wr_admit"] == "clean"
    assert isinstance(fields["wr_wait_ms"], int)
    assert 0 <= fields["wr_wait_ms"] < 100


def test_queued_admission_measures_the_real_wait(ns):
    room = ns["WaitingRoom"](cap=1, admit_timeout=10.0)
    _t, release = _hold_slot(room, "m")
    payload = {}
    result = {}

    def _waiter():
        t0 = time.monotonic()
        clean = room.admit("m", "P2")
        ns["_wr_wait_record"](payload, t0, clean)
        result["clean"] = clean
        room.release("m")

    w = threading.Thread(target=_waiter, daemon=True)
    w.start()
    time.sleep(0.3)          # controlled delay while the slot is held
    release.set()            # holder releases -> waiter admitted
    w.join(5)
    assert not w.is_alive()
    fields = ns["_wr_wait_fields"](payload)
    assert result["clean"] is True
    assert fields["wr_admit"] == "clean"
    assert 250 <= fields["wr_wait_ms"] < 3000, fields


def test_client_gone_is_distinguishable_and_never_reads_as_zero(ns):
    """HELM-195c: admit() no longer times out (admit_timeout is ignored); the only
    non-admission exit is the caller hanging up (alive() False -> None). That wait
    must be recorded as the real wait under its own label, never as 0 / "clean"."""
    room = ns["WaitingRoom"](cap=1, admit_timeout=1.0)
    _t, release = _hold_slot(room, "m")
    payload, got, stop = {}, {}, threading.Event()

    def _waiter():
        t0 = time.monotonic()
        clean = room.admit("m", "P2", alive=lambda: not stop.is_set())
        ns["_wr_wait_record"](payload, t0, clean)
        got["clean"] = clean

    th = threading.Thread(target=_waiter, daemon=True)
    th.start()
    time.sleep(0.3)                        # queued behind the held slot
    stop.set()                             # caller hangs up; admit() polls alive() <= 1 s later
    th.join(timeout=5)
    release.set()
    assert not th.is_alive(), "waiter never returned after the caller hung up"
    fields = ns["_wr_wait_fields"](payload)
    assert got["clean"] is None
    assert fields["wr_admit"] == "client_gone"
    assert fields["wr_wait_ms"] >= 250, fields   # the real wait, not the moment of exit
    assert fields["wr_wait_ms"] != 0


def test_never_entered_is_none_with_null_wait_not_zero(ns):
    fields = ns["_wr_wait_fields"]({})
    assert fields == {"wr_wait_ms": None, "wr_admit": "none"}
    # a non-dict payload (defensive callers) degrades the same way
    assert ns["_wr_wait_fields"](None) == {"wr_wait_ms": None, "wr_admit": "none"}
    # JSON shape a consumer will see: null, never 0
    assert json.loads(json.dumps(fields))["wr_wait_ms"] is None


def test_caller_cannot_forge_the_wait(ns):
    payload = {"_wr_wait_ms": 42, "_wr_admit": "clean", "messages": []}
    ns["_wr_wait_reset"](payload)
    assert "_wr_wait_ms" not in payload and "_wr_admit" not in payload
    assert payload == {"messages": []}
    # after reset, with no admission recorded, the event says none/null
    assert ns["_wr_wait_fields"](payload) == {"wr_wait_ms": None, "wr_admit": "none"}
    # a forged _wr_wait_ms without a recorded outcome is never surfaced either
    assert ns["_wr_wait_fields"]({"_wr_wait_ms": 42}) == {"wr_wait_ms": None, "wr_admit": "none"}
    ns["_wr_wait_reset"](None)  # non-dict tolerated


def test_chain_with_two_admissions_sums_waits_last_outcome_wins(ns):
    payload = {}
    now = time.monotonic()
    ns["_wr_wait_record"](payload, now - 0.100, True)   # real-clock: the code under test reads time.monotonic() itself
    ns["_wr_wait_record"](payload, now - 0.250, False)   # real-clock: the code under test reads time.monotonic() itself
    fields = ns["_wr_wait_fields"](payload)
    assert fields["wr_admit"] == "timeout"
    assert 340 <= fields["wr_wait_ms"] < 600, fields


def test_record_never_raises_between_admit_and_release(ns):
    """PR #2 F-02: an exception here would leak an inflight slot for the life of
    the process, so the helper degrades and logs once with an error id."""
    ns["_WR_WAIT_RECORD_FAULT_LOGGED"] = False
    del ns["_events"][:]
    ns["_wr_wait_record"](None, time.monotonic(), True)          # non-dict: no-op, no raise
    ns["_wr_wait_record"]("not a dict", time.monotonic(), True)
    payload = {"_wr_wait_ms": "x"}                                # forged, uncoercible prior
    ns["_wr_wait_record"](payload, time.monotonic() - 0.05, False)
    assert payload["_wr_admit"] == "timeout"
    assert 40 <= payload["_wr_wait_ms"] < 500, "this admission recorded alone, prior dropped"
    faults = [e for e in ns["_events"] if e["event"] == "wr_wait_record_fault"]
    assert len(faults) == 1 and faults[0]["error_id"] == "HELM-WR-WAIT-BAD-PRIOR"
    assert faults[0]["exception_class"] == "ValueError"
    ns["_wr_wait_record"]({"_wr_wait_ms": None.__class__}, time.monotonic(), True)  # second fault
    assert len([e for e in ns["_events"] if e["event"] == "wr_wait_record_fault"]) == 1, "logged once"


# ------------------------------------------------------- wire body (F-01) ----

_SPILLED = {"messages": [{"role": "user", "content": "x"}], "priority": "P2",
            "_wr_wait_ms": 180000, "_wr_admit": "timeout", "_cloud_escape_approved": True}


def test_ollama_wire_body_lacks_wr_keys(ns):
    payload = dict(_SPILLED)
    body = _wire_body(ns, "_call_ollama", "m", payload)
    assert "_wr_wait_ms" not in body and "_wr_admit" not in body, body
    assert body["model"] == "m" and body["messages"] == payload["messages"]
    assert payload["_wr_wait_ms"] == 180000, "the handler's copy keeps the value for the log line"


def test_openrouter_wire_body_lacks_wr_keys_on_the_spill_path(ns, monkeypatch):
    """wr_timeout_spill → 504 → next tier is cloud: the spilled request must not
    tell OpenRouter how long it waited (HELM-153 class)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    payload = dict(_SPILLED)
    body = _wire_body(ns, "_call_openrouter", "some/model:free", payload)
    assert "_wr_wait_ms" not in body and "_wr_admit" not in body, body
    assert body["model"] == "some/model:free" and body["messages"] == payload["messages"]
    assert payload["_wr_admit"] == "timeout"


def test_every_dict_payload_copy_pops_the_wr_keys():
    """AST: each `body = dict(payload)` is immediately followed by the pop of
    exactly the two log-only keys (no general `_` strip here — HELM-153)."""
    sites = 0
    for node in ast.walk(_tree()):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for i, stmt in enumerate(body):
            if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == "dict"
                    and stmt.value.args and isinstance(stmt.value.args[0], ast.Name)
                    and stmt.value.args[0].id == "payload"
                    and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "body"):
                continue
            sites += 1
            nxt = body[i + 1]
            assert isinstance(nxt, ast.For), f"dict(payload) at line {stmt.lineno} not followed by the pop loop"
            # ST-004 D2: the sites iterate the module constant _WR_PAYLOAD_KEYS (wait, admit,
            # aged; HELM-240 v2.20 added the log-only _options_applied; HELM-248 v2.22 the
            # log-only _ollama_timeout_s)
            assert isinstance(nxt.iter, ast.Name) and nxt.iter.id == "_WR_PAYLOAD_KEYS", ast.dump(nxt.iter)
            keys = set(_load_namespace()["_WR_PAYLOAD_KEYS"])
            assert keys == {"_wr_wait_ms", "_wr_admit", "_wr_aged_levels", "_options_applied",
                            "_ollama_timeout_s", "_gate_wait_ms", "_gate_scope",
                            "_channel", "_channels", "_channel_kind",
                            "_helm_deadline", "_helm_passenger", "_helm_hold_ok",
                            "_hold_ms", "_hold_reason", "_boarded_at"}, keys   # R2 S-2: + HELM-253 gate keys; R2 O-2 channel keys; R2 O-3 lounge keys
            call = nxt.body[0].value
            assert (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "pop" and call.func.value.id == "body")
    assert sites == 2, f"expected _call_ollama and _call_openrouter, found {sites}"


# ----------------------------------------------------------------- wiring ----

def _log_line_event_dicts(tree):
    """(event_name, ast.Dict) for every log_line({... "event": <const> ...}) call."""
    out = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "log_line" and node.args
                and isinstance(node.args[0], ast.Dict)):
            d = node.args[0]
            for k, v in zip(d.keys, d.values):
                if (isinstance(k, ast.Constant) and k.value == "event"
                        and isinstance(v, ast.Constant)):
                    out.append((v.value, d))
    return out


def _spreads_call(d, fn_name):
    return any(k is None and isinstance(v, ast.Call) and isinstance(v.func, ast.Name)
               and v.func.id == fn_name for k, v in zip(d.keys, d.values))


def test_every_route_and_embed_event_spreads_wr_wait_fields():
    seen = collections.Counter()
    for event, d in _log_line_event_dicts(_tree()):
        if event in _EVENTS_WITH_WAIT:
            seen[event] += 1
            assert _spreads_call(d, "_wr_wait_fields"), f"{event} event lacks **_wr_wait_fields(...)"
    assert set(seen) == _EVENTS_WITH_WAIT, f"events found: {dict(seen)}"
    # HELM-178 added a third site: the box-wide THERMAL_HOLD refusal (pre-queue).
    # HELM-195c added a fourth: the WaitingRoom CLIENT_GONE (499) exit.
    # HELM-266 added a fifth: the contiguous-memory gate refusal (503 HELM_CONTIG_DEFER).
    assert seen["embed_fail"] == 5, ("embed_fail is emitted at five sites (isolation refusal, "
                                     "thermal hold, waiting-room client_gone, contig-gate refusal, "
                                     "ollama failure)")


def test_response_format_translate_carries_identity():
    hits = [d for ev, d in _log_line_event_dicts(_tree()) if ev == "response_format_translate"]
    assert len(hits) == 1
    assert _spreads_call(hits[0], "identify"), "response_format_translate still logs agent_id: None"


def test_every_admit_call_is_followed_by_wr_wait_record():
    """Each `x = _WAITING_ROOM.admit(...)` statement is immediately followed by
    `_wr_wait_record(<payload>, _wr_t0, x)` — the measurement cannot drift away
    from the admission it measures."""
    sites = 0
    for node in ast.walk(_tree()):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for i, stmt in enumerate(body):
            if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Attribute)
                    and stmt.value.func.attr == "admit"
                    and isinstance(stmt.value.func.value, ast.Name)
                    and stmt.value.func.value.id == "_WAITING_ROOM"):
                continue
            sites += 1
            assert i + 1 < len(body), "admit() is the last statement"
            nxt = body[i + 1]
            assert (isinstance(nxt, ast.Expr) and isinstance(nxt.value, ast.Call)
                    and isinstance(nxt.value.func, ast.Name)
                    and nxt.value.func.id == "_wr_wait_record"), \
                f"admit() at line {stmt.lineno} not followed by _wr_wait_record()"
            args = nxt.value.args
            assert len(args) == 3 and isinstance(args[1], ast.Name) and args[1].id == "_wr_t0"
            assert isinstance(args[2], ast.Name) and args[2].id == stmt.targets[0].id
            # t0 is taken on the statement right before admit()
            prev = body[i - 1]
            assert (isinstance(prev, ast.Assign) and prev.targets[0].id == "_wr_t0"), \
                f"_wr_t0 not taken immediately before admit() at line {stmt.lineno}"
    # HELM-175: the HF worker path (_hf_run) is the third admit site, same invariant.
    assert sites == 3, f"expected the dispatch(), _handle_embeddings and _hf_run admit sites, found {sites}"


def test_dispatch_with_fallback_resets_before_the_chain():
    fn = next(n for n in _tree().body
              if isinstance(n, ast.FunctionDef) and n.name == "_dispatch_with_fallback")
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == "_wr_wait_reset"]
    assert len(calls) == 1
    loop = next(n for n in fn.body if isinstance(n, ast.For))
    assert calls[0].lineno < loop.lineno, "reset must precede the tier loop"
