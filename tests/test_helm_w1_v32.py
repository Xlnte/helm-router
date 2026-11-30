"""HELM v3.2 Wave 1 small-fix batch tests (5.5 build of the brief, 20261101).

Same safety pattern as the other suites: the proxy is never imported; functions are
AST-extracted from helm-proxy-v2.py and exec'd in an isolated namespace with fakes. No
network, no config reads, no database.

One regression test per fix plus one per failure path (~50 % rule, decision 20261030).

Run:  python3 -m pytest tests/test_helm_w1_v32.py -q
"""
import ast
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest
from _clock import whole_second_now  # noqa: E402  HELM-495 C9

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())


def load(funcs=(), consts=(), seed=None):
    """Exec the named top-level functions / constant assignments into a fresh namespace."""
    funcs, consts = set(funcs), set(consts)
    keep, got = [], set()
    for node in _TREE.body:
        if isinstance(node, ast.FunctionDef) and node.name in funcs:
            keep.append(node)
            got.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            if names & consts:
                keep.append(node)
                got |= names & consts
    missing = (funcs | consts) - got
    assert not missing, f"missing in {_SRC}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {"__name__": "helm_w1_v32_test_ns", "os": os, "re": re, "time": time, "json": json,
          "threading": threading}
    ns.update(seed or {})
    exec(compile(mod, str(_SRC), "exec"), ns)
    return ns


# ============================================================ S-1 HELM-224 inline comments
def test_s1_inline_comment_stripped_hash_in_token_kept(tmp_path):
    ns = load(["_strip_inline_comment", "_parse_kv_conf"])
    f = tmp_path / "helm.conf"
    f.write_text("A=1  # a note\nB=abc#def\nC=  # only\nD=x # y # z\n")
    got = ns["_parse_kv_conf"](str(f))
    assert got == {"A": "1", "B": "abc#def", "C": "", "D": "x"}


def test_s1_comment_lines_still_yield_no_key(tmp_path):
    ns = load(["_strip_inline_comment", "_parse_kv_conf"])
    f = tmp_path / "helm.conf"
    f.write_text("# KEY=5\n   # OTHER=6\nREAL=7\n")
    assert ns["_parse_kv_conf"](str(f)) == {"REAL": "7"}


# ============================================================ S-2 HELM-155 priority cap
def test_s2_cloud_refusal_priority_string_capped():
    events = []
    ns = load(["_log_cloud_refusal"], seed={"_tier_modality_of": lambda s: "chat", "log_line": events.append})
    ns["_log_cloud_refusal"]("escape", "r", {}, {"priority": "P" * 500})
    ns["_log_cloud_refusal"]("escape", "r", {}, {"priority": 3})
    ns["_log_cloud_refusal"]("escape", "r", {}, {})
    assert len(events[0]["priority"]) == 40
    assert events[1]["priority"] == 3 and events[2]["priority"] is None


# ============================================================ S-3 HELM-153 OpenRouter body
_INTERNAL = ["priority", "never_cloud", "agent_id", "app_id", "task_type", "task_id", "lane",
             "live_route", "max_price_per_mtok", "allow_cloud_on_delay", "cloud_fallback", "_helm_passenger",
             "_wr_wait_ms", "_memfit_cold", "_semantic_model"]


def _or_ns():
    return load(["_openrouter_body"], ["_WR_PAYLOAD_KEYS", "_UPSTREAM_INTERNAL_KEYS"])


def test_s3_openrouter_body_drops_internal_keeps_openai_fields():
    ns = _or_ns()
    payload = {k: 1 for k in _INTERNAL}
    payload.update({"messages": [{"role": "user", "content": "x"}], "model": "caller-model",
                    "temperature": 0.2, "tools": [{"type": "function"}], "user": "u1"})
    body = ns["_openrouter_body"](payload, "tier/model:free")
    assert not [k for k in _INTERNAL if k in body]
    assert body["messages"] == payload["messages"] and body["temperature"] == 0.2
    assert body["tools"] == payload["tools"] and body["user"] == "u1"
    assert "priority" in payload                      # caller's dict is not mutated


def test_s3_openrouter_body_model_is_tier_model():
    body = _or_ns()["_openrouter_body"]({"model": "other", "messages": []}, "tier/x")
    assert body["model"] == "tier/x"


# ============================================================ S-4 HELM-286 model_requested
def _log_dict_keys(event_name):
    """Keys of every log_line({... "event": <event_name> ...}) dict literal in the proxy."""
    out = []
    for node in ast.walk(_TREE):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "log_line"
                and node.args and isinstance(node.args[0], ast.Dict)):
            d = node.args[0]
            ev = [v.value for k, v in zip(d.keys, d.values)
                  if isinstance(k, ast.Constant) and k.value == "event" and isinstance(v, ast.Constant)]
            if ev == [event_name]:
                out.append({k.value for k in d.keys if isinstance(k, ast.Constant)})
    return out


def test_s4_model_requested_and_substituted_classification():
    ns = load(["_literal_model_requested", "_model_substituted"])
    req = ns["_literal_model_requested"]({"model": "mistral-decommissioned:7b"})
    assert req == "mistral-decommissioned:7b"
    assert ns["_model_substituted"](req, "huihui-e2b-16k") is True
    # helm/* names, an exact tier-model match, an absent model: not a substitution
    assert ns["_model_substituted"]("helm/small", "huihui-e2b-16k") is False
    assert ns["_model_substituted"]("huihui-e2b-16k", "huihui-e2b-16k") is False
    assert ns["_literal_model_requested"]({}) is None and ns["_literal_model_requested"]({"model": 5}) is None
    assert ns["_model_substituted"](None, "x") is False


def test_s4_legacy_route_and_generate_events_carry_the_fields():
    for ev in ("legacy_route", "legacy_generate"):
        dicts = _log_dict_keys(ev)
        assert dicts, ev
        assert all({"model_requested", "model_substituted"} <= d for d in dicts), ev


# ============================================================ S-5 HELM-131 visible signal
def _sub_ns():
    metrics = {"model_substituted_total": 0, "by_model_requested": {}}
    return load(["_model_substituted", "_model_substitution_headers", "_hdr_safe", "_bump_bounded"],
                ["_METRICS_BY_AGENT_MAX"],
                seed={"_METRICS": metrics, "_metrics_lock": threading.Lock(), "log_line": lambda e: None})


def test_s5_substituted_literal_model_gets_headers_and_counter():
    ns = _sub_ns()
    base = {"X-HELM-Admitted": "true"}
    out = ns["_model_substitution_headers"]("mistral-decommissioned:7b", "huihui-e2b-16k", base)
    assert out["X-HELM-Model-Requested"] == "mistral-decommissioned:7b"
    assert out["X-HELM-Model-Served"] == "huihui-e2b-16k" and out["X-HELM-Admitted"] == "true"
    assert ns["_METRICS"]["model_substituted_total"] == 1
    assert ns["_METRICS"]["by_model_requested"] == {"mistral-decommissioned:7b": 1}
    assert "X-HELM-Model-Requested" not in base          # caller's dict untouched


def test_s5_non_substituted_requests_are_byte_identical():
    ns = _sub_ns()
    base = {"X-HELM-Admitted": "true"}
    for req in ("helm/small", "huihui-e2b-16k", None):
        assert ns["_model_substitution_headers"](req, "huihui-e2b-16k", base) is base
    assert ns["_METRICS"]["model_substituted_total"] == 0 and ns["_METRICS"]["by_model_requested"] == {}


def test_s5_hostile_model_name_cannot_break_the_header():
    ns = _sub_ns()
    out = ns["_model_substitution_headers"]("evil\r\nX-Injected: 1☃" + "z" * 400, "m", {})
    v = out["X-HELM-Model-Requested"]
    assert "\r" not in v and "\n" not in v and v.isascii() and len(v) <= 200


# ============================================================ S-6 HELM-256 embed usage
def test_s6_embed_usage_uses_prompt_eval_count():
    ns = load(["_embed_usage"])
    assert ns["_embed_usage"]({"prompt_eval_count": 7}, ["a b c d"]) == (7, False)
    assert ns["_embed_usage"]({"prompt_eval_count": 0}, ["a b"]) == (0, False)   # present zero is real


def test_s6_embed_usage_falls_back_to_word_count_flagged():
    ns = load(["_embed_usage"])
    assert ns["_embed_usage"]({"embeddings": [[0.1]]}, ["one two three", "four"]) == (4, True)
    assert ns["_embed_usage"]({"prompt_eval_count": "7"}, ["a b"]) == (2, True)    # wrong type
    assert ns["_embed_usage"]({"prompt_eval_count": True}, ["a b"]) == (2, True)   # bool is not a count
    assert ns["_embed_usage"](None, ["a"]) == (1, True)


# ============================================================ S-7 HELM-137 task_type alias
def _tt_ns():
    routes = {"classifications": {"drafting": {}, "retrieval": {}}}
    return load(["classify", "_task_type_alias_fields"], ["_TASK_TYPE_ALIASES"], seed={"_routes": routes})


def test_s7_classification_is_a_known_alias_landing_on_drafting():
    ns = _tt_ns()
    assert ns["classify"]("classification", "metrics-lead-classifier") == "drafting"
    assert ns["classify"]("bogus", "x") == "drafting"          # unknown still falls back
    assert ns["_task_type_alias_fields"]("classification") == {"task_type_alias": "classification"}
    assert ns["_task_type_alias_fields"]("drafting") == {} and ns["_task_type_alias_fields"](None) == {}


def test_s7_validator_accepts_alias_but_still_flags_bogus():
    """The soft validator derives its known set from _TASK_TYPE_ALIASES (source pin + behaviour)."""
    src = _SRC.read_text()
    assert "k for k in _TASK_TYPE_ALIASES if isinstance(k, str) and k" in src
    aliases = load([], ["_TASK_TYPE_ALIASES"])["_TASK_TYPE_ALIASES"]
    known = {"drafting"} | {k for k in aliases if isinstance(k, str) and k}
    assert "classification" in known and "bogus" not in known


# ============================================================ S-8 HELM-300 swap_low after pending
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helm292_memfit_swap_gate as _t292

GB = 1024 ** 3


@pytest.fixture
def mf(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    events = []
    ns = _t292._load(events)
    ns["_events"] = events
    return ns


def _decide(ns, avail_gib, swap_free, **kw):
    key = ns["_isolation_model_key"](_t292.GEMMA)
    return ns["_memfit_decide"](_t292.GEMMA, "agent", 5, [], {key: 17 * GB}, int(avail_gib * GB),
                                memstat=_t292._memstat(swap_free=swap_free), **kw)


def test_s8_swap_low_sees_pending_reservations(mf):
    # need for the 17 GiB model = 39.75 GiB; 52 GiB available -> 12.25 GiB headroom: no gate
    d = _decide(mf, 52, 0.1)
    assert d["action"] == "fits" and "gates" not in d
    # another admitted cold load holds 10 GiB: headroom after pending = 2.25 GiB < 5 -> swap_low
    mf["_MEMFIT_STATE"]["pending"][("global", "other-model")] = (10 * GB, time.monotonic())
    d = _decide(mf, 52, 0.1)
    assert d["action"] == "defer" and d["reason"] == "swap_low" and d["gates"] == ["swap_low"]
    assert d["pending_bytes"] == 10 * GB and d["mem_available_bytes"] == 42 * GB


def test_s8_no_pending_decision_unchanged_and_gate_order_kept(mf):
    d = _decide(mf, 52, 5.0)                      # swap available: never swap_low
    assert d["action"] == "fits"
    # swap gone + PSI high + big relief hold: documented order swap_low, psi_high, relief_hold
    ms = _t292._memstat(swap_free=0.1, psi_some=50.0)
    key = mf["_isolation_model_key"](_t292.GEMMA)
    d = mf["_memfit_decide"](_t292.GEMMA, "agent", 5, [], {key: 17 * GB}, int(41 * GB), memstat=ms, relief_hold=True)
    assert d["gates"] == ["swap_low", "psi_high", "relief_hold"]


# ============================================================ S-9 HELM-165 helm_attrib ss fault
def _attrib():
    import importlib.util
    spec = importlib.util.spec_from_file_location("helm_attrib_w1", _ROOT / "attrib" / "helm_attrib.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)          # constants only; ensure_dirs() runs from main() alone
    return mod


def test_s9_ss_timeout_returns_none_not_empty_and_counts(monkeypatch):
    import subprocess
    m = _attrib()

    def _boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="ss", timeout=5)

    monkeypatch.setattr(m.subprocess, "run", _boom)
    assert m.get_ollama_connections() is None
    assert m.SS_FAULT["failures_total"] == 1 and "timed out" in m.SS_FAULT["last_error"]

    class _R:   # non-zero exit is a fault too
        returncode, stdout, stderr = 1, "", "boom"

    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: _R())
    assert m.get_ollama_connections() is None and m.SS_FAULT["failures_total"] == 2


def test_s9_normal_ss_output_returns_list_counter_unchanged(monkeypatch):
    m = _attrib()

    class _R:
        returncode = 0
        stdout = ""      # no established connections: legitimately empty
        stderr = ""

    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: _R())
    assert m.get_ollama_connections() == [] and m.SS_FAULT["failures_total"] == 0


# ============================================================ S-10 HELM-308 v2.33 FILE items
import test_helm307_residency as _t307


@pytest.fixture
def rs(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    events = []
    n = _t307._load(events)
    n["_events"] = events
    return n


def test_s10a_bad_keep_alive_config_counted_and_log_rate_limited(rs):
    rs["_routes"]["residency"]["on_demand_keep_alive"]["default"] = True    # bool: not a duration
    assert rs["_residency_keep_alive"]("some-model:latest") is None
    assert rs["_residency_keep_alive"]("some-model:latest") is None
    assert rs["_RESIDENCY_STATE"]["config_errors_total"] == 2
    assert len([e for e in rs["_events"] if e["event"] == "residency_config_invalid"]) == 1
    assert rs["_residency_status"]()["config_errors_total"] == 2
    rs["_RESIDENCY_CFG_FAULT_LAST"]["mono"] -= 61                            # next window: logs again
    rs["_residency_keep_alive"]("some-model:latest")
    assert len([e for e in rs["_events"] if e["event"] == "residency_config_invalid"]) == 2


def _note_ns():
    return load(["_memfit_note_done", "_memfit_note_use", "_memfit_conf", "_memfit_prio_num", "_isolation_model_key"],
                ["_MEMFIT_DEFAULTS", "_MEMFIT_LOCK", "_MEMFIT_STATE", "_MEMFIT_MODEL_USE_MAX"],
                seed={"_conf": {}, "_conf_bad_value": lambda k, v, d, e: d})


def test_s10b_note_done_only_on_2xx_and_flag_on(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    ns = _note_ns()
    assert ns["_memfit_note_done"]("m:1", 5, 200, now=100.0) is True
    key = ns["_isolation_model_key"]("m:1")
    assert ns["_MEMFIT_STATE"]["model_use"][key]["last_mono"] == 100.0
    assert ns["_memfit_note_done"]("m:1", 5, 502, now=200.0) is False          # failed call: no refresh
    assert ns["_memfit_note_done"]("m:1", 5, None, now=200.0) is False
    assert ns["_MEMFIT_STATE"]["model_use"][key]["last_mono"] == 100.0
    ns["_conf"]["HELM_MEMFIT_NOTE_USE_ON_DONE"] = "false"                      # hot rollback flag
    assert ns["_memfit_note_done"]("m:1", 5, 200, now=300.0) is False
    assert ns["_MEMFIT_STATE"]["model_use"][key]["last_mono"] == 100.0


def test_s10c_relief_flipping_between_tick_start_and_unload_skips_the_unload(rs, monkeypatch):
    monkeypatch.setenv("HELM_RESIDENCY_ENFORCE", "true")
    box = _t307._Box({_t307.MAIN: [(_t307.HEAVY, 22 * GB, None)]})
    _t307._use(rs, _t307.HEAVY, 0.0)
    inner = box.run

    def _run_then_relief(cmd, **kw):                 # runs AFTER the tick-start hold read
        rs["_MEMRELIEF_STATE"]["hold"] = True
        return inner(cmd, **kw)

    box.run = _run_then_relief
    assert _t307._tick(rs, box, 5000.0) == "skipped_relief"
    assert box.posts == [] and rs["_RESIDENCY_STATE"]["skipped_relief_total"] == 1
    assert rs["_RESIDENCY_STATE"]["unloads_total"] == 0


# ============================================================ S-12 HELM-318 no-model embed default
def test_s12_no_model_defaults_to_helm_embed_marked():
    ns = load(["_embed_model_or_default", "_embed_default_headers", "_hdr_safe"])
    assert ns["_embed_model_or_default"]({"input": "x"}) == ("helm/embed", True)
    assert ns["_embed_model_or_default"]({"model": "", "input": "x"}) == ("helm/embed", True)
    assert ns["_embed_model_or_default"](None) == ("helm/embed", True)
    base = {"X-HELM-Admitted": "true"}
    out = ns["_embed_default_headers"](True, "qwen3-embedding:0.6b-q8_0", base)
    assert out["X-HELM-Embed-Model-Defaulted"] == "qwen3-embedding:0.6b-q8_0" and "X-HELM-Embed-Model-Defaulted" not in base


def test_s12_explicit_model_is_byte_identical_path():
    ns = load(["_embed_model_or_default", "_embed_default_headers", "_hdr_safe"])
    assert ns["_embed_model_or_default"]({"model": "qwen3-embedding:0.6b-q8_0"}) == ("qwen3-embedding:0.6b-q8_0", False)
    base = {"X-HELM-Admitted": "true"}
    assert ns["_embed_default_headers"](False, "m", base) is base


def test_s12_helm_embed_resolves_through_the_shipped_semantic_model():
    """The default lands on the configured embedder: helm/embed exists in the shipped routes file."""
    import yaml
    routes = yaml.safe_load((_ROOT / "config" / "helm-routes.yaml.example").read_text())  # HELM-320: the shipped template
    assert routes["semantic_models"]["helm/embed"]["embed_model"] == "qwen3-embedding:0.6b-q8_0"


# ============================================================ S-13 HELM-191 / HELM-204 SSE + /v1/models
_COMPLETION = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "m1",
               "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


def test_s13_sse_chunks_for_a_content_reply():
    chunks = load(["_sse_chunks_from_completion"])["_sse_chunks_from_completion"](_COMPLETION)
    assert len(chunks) == 3 and all(c["object"] == "chat.completion.chunk" and c["model"] == "m1" for c in chunks)
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert chunks[1]["choices"][0]["delta"] == {"content": "ok"}
    assert [c["choices"][0]["finish_reason"] for c in chunks] == [None, None, "stop"]
    assert chunks[2]["choices"][0]["delta"] == {} and chunks[2]["usage"]["total_tokens"] == 4
    assert "usage" not in chunks[1]


def test_s13_sse_chunks_for_tool_calls_and_empty_content():
    f = load(["_sse_chunks_from_completion"])["_sse_chunks_from_completion"]
    tc = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    resp = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tc]}, "finish_reason": "tool_calls"}]}
    chunks = f(resp)
    assert chunks[1]["choices"][0]["delta"]["tool_calls"] == [{**tc, "index": 0}]
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls" and "usage" not in chunks[-1]
    # empty content, no tools: chunk 2 omitted; malformed/non-dict input never raises
    assert len(f({"choices": [{"message": {"content": ""}}]})) == 2
    assert len(f(None)) == 2 and f(None)[-1]["choices"][0]["finish_reason"] == "stop"


def test_s13_v1_models_body_shape():
    ns = load(["_v1_models_body", "_semantic_models_cfg"],
              seed={"_routes": {"semantic_models": {"helm/small": {}, "helm/embed": {}}}})
    body = ns["_v1_models_body"]({"tiers": [{"model": "m1"}, {"model": "m1"}, {"model": None}],
                                  "ollama_installed": ["m1", "m2", None]})
    ids = [d["id"] for d in body["data"]]
    assert body["object"] == "list" and ids == ["helm/small", "helm/embed", "m1", "m2"]
    assert len(set(ids)) == len(ids) and all(d["created"] == 0 and d["object"] == "model" for d in body["data"])
    assert ns["_v1_models_body"](None)["data"] == [] or ns["_v1_models_body"](None)["object"] == "list"


def _handler_method(name):
    for node in _TREE.body:
        if isinstance(node, ast.ClassDef) and node.name == "Handler":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == name:
                    return fn
    raise AssertionError(name)


def test_s13_reply_sse_wire_format_and_broken_pipe():
    import io
    fn = _handler_method("_reply_sse")
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    events = []
    ns = {"json": json, "BrokenPipeError": BrokenPipeError, "ConnectionResetError": ConnectionResetError,
          "log_line": events.append}
    exec(compile(mod, str(_SRC), "exec"), ns)

    class H:
        def __init__(self, fail=False):
            self.sent, self.hdr, self.wfile, self.fail = None, [], io.BytesIO(), fail

        def send_response(self, c): self.sent = c
        def send_header(self, k, v): self.hdr.append((k, v))
        def end_headers(self):
            if self.fail:
                raise BrokenPipeError("gone")

    h = H()
    chunks = load(["_sse_chunks_from_completion"])["_sse_chunks_from_completion"](_COMPLETION)
    ns["_reply_sse"](h, chunks, {"X-HELM-Admitted": "true"})
    body = h.wfile.getvalue().decode()
    assert h.sent == 200 and ("Content-Type", "text/event-stream; charset=utf-8") in h.hdr
    assert not [k for k, _ in h.hdr if k.lower() == "content-length"]
    frames = [f for f in body.split("\n\n") if f]
    assert all(f.startswith("data: ") for f in frames) and frames[-1] == "data: [DONE]"
    assert json.loads(frames[-2][6:])["choices"][0]["finish_reason"] == "stop"
    ns["_reply_sse"](H(fail=True), chunks, {})                       # caller hung up: logged, no raise
    assert events and events[0]["event"] == "reply_write_failed"


# ============================================================ S-16 HELM-207 cloud_policy default never
import test_helm201_minimax as _t201


@pytest.fixture
def mm(monkeypatch):
    return _t201._load(monkeypatch)


def test_s16_unregistered_identity_defaults_to_never(mm):
    assert mm["_cloud_policy_for"](["unknown-agent"]) == ("never", "default")
    ok, reason, _ = mm["_minimax_gate"](_t201._body("unknown-agent"), ["unknown-agent"], ())
    assert (ok, reason) == (False, "policy_never")


def test_s16_registered_row_keeps_the_lane(mm):
    mm["_priorities"]["cloud_policy"]["example-cloud-test"] = "shared:minimax"
    assert mm["_cloud_policy_for"](["example-cloud-test"]) == ("shared:minimax", "priorities")
    ok, _reason, pkey = mm["_minimax_gate"](_t201._body("example-cloud-test"), ["example-cloud-test"], ())
    assert (ok, pkey) == (True, "minimax")


def test_s16_default_refusal_is_named_and_counted_registered_refusal_is_not(mm):
    body = _t201._body("unknown-agent", lane="explicit")
    _chain, refusal = mm["_prepend_cloud_lane"]([("LOCAL_MID", {"provider": "ollama"})], body, "unknown-agent")
    assert refusal["reason"] == "policy_never" and refusal["policy_source"] == "default"
    ev = [e for e in mm["_events"] if e["event"] == "cloud_refused"][-1]
    assert ev["policy_source"] == "default" and "census" in ev["hint"]
    assert mm["_METRICS"]["cloud_policy_default_refusals_total"] == 1
    # an explicit census `never` row is a different cause: no default marker, no count
    body2 = _t201._body("nope-app", lane="explicit")
    _c, refusal2 = mm["_prepend_cloud_lane"]([("LOCAL_MID", {"provider": "ollama"})], body2, "nope-app")
    assert refusal2["reason"] == "policy_never" and "policy_source" not in refusal2
    assert mm["_METRICS"]["cloud_policy_default_refusals_total"] == 1


def _sync():
    import importlib.util
    spec = importlib.util.spec_from_file_location("helm_priorities_sync_w1", _ROOT / "telemetry" / "helm_priorities_sync.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_s16_sync_emits_census_cloud_policy_rows_and_default_is_never():
    sync = _sync()
    assert sync.CLOUD_POLICY_DEFAULT == "never"
    rows = [{"system_key": k, "default_priority": 6, "never_cloud": nc, "cloud_policy": cp}
            for k, nc, cp in (("alpha", False, "shared:minimax"), ("beta", False, "never"), ("gamma", False, None),
                              ("example-memory", True, "never"), ("example-memory-search", True, "never"), ("example-memory-augment", True, "never"))]
    text = sync.generate_yaml(rows, {"memory_roster": ["example-memory", "example-memory-search", "example-memory-augment"]})
    import yaml
    doc = yaml.safe_load(text)
    # the opt-in is listed (it is no longer the default, so omitting it would silently close the lane);
    # explicit nevers stay so "never on ANY identity wins" keeps working; a NULL row is not invented
    assert doc["cloud_policy"] == {"alpha": "shared:minimax", "beta": "never", "example-memory": "never",
                                   "example-memory-search": "never", "example-memory-augment": "never"}


# ============================================================ S-17 HELM-293 memory callers wait on swap_low
def _mem_admit(ns, model, agent, memstat, avail_gib, hold_ok=True):
    oll = _t292._Ollama({_t292.MAIN: {}}, mem_available=int(avail_gib * GB))
    return ns["_memfit_admit"](model, agent, 3, fetch=oll.fetch, post=oll.post, sleep=lambda s: None,
                               meminfo=oll.meminfo, memstat=memstat, show_post=oll.show, hold_ok=hold_ok)


def test_s17_memory_caller_large_cold_load_waits_on_swap_low_only(mf):
    # swap gone, 3.85 GiB headroom, AND PSI high: a memory caller is gated on swap_low alone
    ms = _t292._memstat(swap_free=0.1, psi_some=60.0, psi_full=20.0)
    ok, body, cold = _mem_admit(mf, _t292.GEMMA, "example-memory-core-search", ms, 43.6)
    assert (ok, cold) == (False, False)
    assert body["memory_caller_wait"] is True and body["gates"] == ["swap_low"] and body["reason"] == "swap_low"
    assert "_defer_detail" in body            # hold_ok path: dispatch logs lounge_hold once


def test_s17_memory_embedder_and_small_or_resident_models_are_never_gated(mf):
    ms = _t292._memstat(swap_free=0.1, psi_some=60.0)
    assert _mem_admit(mf, _t292.QWEN_EMB, "example-memory-core-search", ms, 43.6) == (True, None, False)   # embedder
    assert _mem_admit(mf, _t292.TINY, "example-memory-core-search", ms, 43.6) == (True, None, False)       # 7 GiB < 8 GiB threshold
    # swap fine, PSI high, not enough room: psi_high / no_fit never apply to a memory caller
    ms2 = _t292._memstat(swap_free=10.0, psi_some=60.0)
    assert _mem_admit(mf, _t292.GEMMA, "example-memory-core-search", ms2, 20.0) == (True, None, False)


def test_s17_non_memory_decision_is_byte_identical(mf):
    key = mf["_isolation_model_key"](_t292.GEMMA)
    args = (_t292.GEMMA, "agent", 5, [], {key: 17 * GB}, int(43.6 * GB))
    kw = {"memstat": _t292._memstat(swap_free=0.1, psi_some=60.0)}
    plain = mf["_memfit_decide"](*args, **kw)
    explicit_none = mf["_memfit_decide"](*args, gates_allowed=None, min_size_bytes=None, **kw)
    assert plain == explicit_none and plain["action"] == "defer" and plain["gates"] == ["swap_low", "psi_high"]
    assert mf["_memfit_decide"](*args, gates_allowed=("swap_low",), min_size_bytes=8 * GB, **kw)["gates"] == ["swap_low"]


def test_s17_wait_impossible_admits_and_logs_once_never_refuses(mf):
    ms = _t292._memstat(swap_free=0.1)
    for _ in range(2):
        assert _mem_admit(mf, _t292.GEMMA, "example-memory-core-search", ms, 43.6, hold_ok=False) == (True, None, False)
    ev = [e for e in mf["_events"] if e["event"] == "memfit_memory_wait_unavailable"]
    assert len(ev) == 1 and mf["_MEMFIT_STATE"]["memory_wait_unavailable_total"] == 2


def test_s17_hold_eligibility_for_memory_only_with_memory_wait():
    import test_lounge_hold as _tlh
    ns = _tlh._hold_ns()
    p = _tlh._payload(agent="example-memory")
    assert ns["_lounge_hold_eligible"](p, "example-memory") is False                      # ordinary reasons: never held
    assert ns["_lounge_hold_eligible"](p, "example-memory", memory_wait=True) is True     # the swap_low wait
    assert ns["_lounge_hold_eligible"](_tlh._payload(hold_ok=False), "example-memory", memory_wait=True) is False


# ============================================================ S-18 HELM-306 memrelief hard line
def test_s18_psi_full_and_low_memavail_are_danger_even_with_swap_free(mf):
    d, why = mf["_memrelief_danger"], mf["_memrelief_danger_reason"]
    ms = _t292._memstat(swap_free=20.0, psi_some=2.0, psi_full=35.0, avail=60.0)
    assert d(ms) is True and why(ms) == "psi_full"
    ms = _t292._memstat(swap_free=20.0, psi_some=2.0, psi_full=1.0, avail=3.5)
    assert d(ms) is True and why(ms) == "memavail_hard"
    # the calm case stays calm (regression for today's behaviour) and v2.31's swap rule keeps its reason
    ms = _t292._memstat(swap_free=20.0, psi_some=2.0, psi_full=10.0, avail=20.0)
    assert d(ms) is False and why(ms) is None
    ms = _t292._memstat(swap_free=0.5, psi_some=12.0, psi_full=0.0, avail=40.0)
    assert d(ms) is True and why(ms) == "swap"


def test_s18_thresholds_are_tunables_and_off_switches_work(mf):
    ms = _t292._memstat(swap_free=20.0, psi_some=2.0, psi_full=35.0, avail=3.0)
    mf["_conf"]["HELM_MEMRELIEF_PSI_FULL_PCT"] = "101"
    mf["_conf"]["HELM_MEMRELIEF_MEMAVAIL_HARD_GB"] = "0"
    assert mf["_memrelief_danger"](ms) is False              # both off = exactly today's rule
    mf["_conf"]["HELM_MEMRELIEF_MEMAVAIL_HARD_GB"] = "5"
    assert mf["_memrelief_danger_reason"](ms) == "memavail_hard"
    assert "psi_full_pct" in mf["_memrelief_status"]()["thresholds"] and "memavail_hard_gb" in mf["_memrelief_status"]()["thresholds"]
    # a hold entered on the hard line is not "recovered" while it is still crossed; once cleared it exits
    mf["_conf"]["HELM_MEMRELIEF_MEMAVAIL_HARD_GB"] = "4"
    low = _t292._memstat(swap_free=20.0, psi_some=1.0, psi_full=1.0, avail=3.0)
    assert mf["_memrelief_recover_reason"](low) is None
    assert mf["_memrelief_recover_reason"](_t292._memstat(swap_free=20.0, psi_some=1.0, psi_full=1.0, avail=30.0)) == "swap"
    assert mf["_MEMRELIEF_DEFAULTS"]["HELM_MEMRELIEF_EXIT_MEMAVAIL_GB"] > mf["_MEMRELIEF_DEFAULTS"]["HELM_MEMRELIEF_MEMAVAIL_HARD_GB"]


def test_s18_candidates_idle_non_memory_first_never_protected_or_inflight(mf):
    now = whole_second_now()   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    mf["_memfit_note_use"](_t292.HEAVY, 5, now=now - 600)
    mf["_memfit_note_use"]("big", 5, now=now - 100)
    mf["_WAITING_ROOM"].inflight[mf["_isolation_model_key"](_t292.GEMMA)] = 1     # in flight: never a candidate
    loaded = [((None, "ollama"), [{"name": _t292.HEAVY, "size": 22 * GB}, {"name": "big:latest", "size": 48 * GB},
                                  {"name": _t292.GEMMA, "size": 17 * GB}, {"name": _t292.QWEN_EMB, "size": GB}])]
    c = mf["_memrelief_candidates"](loaded, mf["_memfit_protected_models"](), now)
    assert [x[2] for x in c] == ["big", mf["_isolation_model_key"](_t292.HEAVY)]   # largest idle first; embedder + in-flight excluded


# ============================================================ S-19 HELM-263 untrack generated config
def test_s19_generated_config_is_untracked_and_templates_parse():
    import subprocess
    import yaml
    tracked = subprocess.run(["git", "-C", str(_ROOT), "ls-files", "config"], capture_output=True, text=True,
                             check=True).stdout.split()
    for real in ("config/helm-priorities.yaml", "config/helm-apps.yaml", "config/helm-state.json"):
        assert real not in tracked, real
        assert real + ".example" in tracked, real
    assert isinstance(yaml.safe_load((_ROOT / "config/helm-priorities.yaml.example").read_text())["map"], dict)
    assert isinstance(yaml.safe_load((_ROOT / "config/helm-apps.yaml.example").read_text())["apps"], dict)
    assert json.loads((_ROOT / "config/helm-state.json.example").read_text()) == {"enabled": False}
    ignored = (_ROOT / ".gitignore").read_text().splitlines()
    for real in ("config/helm-priorities.yaml", "config/helm-apps.yaml", "config/helm-state.json"):
        assert real in [line.strip() for line in ignored], real          # a bare line: gitignore has no inline comments
        # git itself must agree (F-1: a trailing "# comment" made the pattern inert)
        assert subprocess.run(["git", "-C", str(_ROOT), "check-ignore", "-q", real]).returncode == 0, real


# ============================================================ S-20 HELM-226 + HELM-95 delete dead cloud tiers
def _chain_ns(routes):
    events = []
    ns = load(["pick_tier_chain", "_note_unknown_tier"],
              ["_UNKNOWN_TIER_LOCK", "_UNKNOWN_TIER_LAST", "_UNKNOWN_TIER_LOG_INTERVAL_S"],
              seed={"_routes": routes, "forced_model": None, "log_line": events.append,
                    "_metrics_lock": threading.Lock(), "_METRICS": {},
                    "resolve_app_llm_access": lambda a: ["FORGE"],
                    "order_tiers_by_access": lambda chain, acc, master: chain,
                    "_cloud_master_enabled": lambda: False, "sys": sys})
    ns["_events"] = events
    return ns


def test_s20_unknown_tier_is_logged_once_counted_and_dropped():
    routes = {"tiers": {"LOCAL_A": {"provider": "ollama", "model": "m"}},
              "classifications": {"drafting": {"local_tier": "LOCAL_A", "cloud_tier": "CLOUD_FREE"}}}
    ns = _chain_ns(routes)
    for _ in range(3):
        chain = ns["pick_tier_chain"]("drafting", "agent-x", False)
        assert [k for k, _s in chain] == ["LOCAL_A"]           # served from what exists, as before
    ev = [e for e in ns["_events"] if e["event"] == "route_unknown_tier"]
    assert len(ev) == 1 and ev[0]["error_id"] == "HELM-ROUTE-UNKNOWN-TIER" and ev[0]["tier"] == "CLOUD_FREE"
    assert ns["_METRICS"]["unknown_tier_total"] == 3


def test_s20_shipped_routes_have_no_dead_cloud_tiers_and_every_tier_reference_is_defined():
    import yaml
    routes = yaml.safe_load((_ROOT / "config" / "helm-routes.yaml.example").read_text())  # HELM-320: the shipped template
    tiers = routes["tiers"]
    assert "CLOUD_FREE" not in tiers and "CLOUD_PREMIUM" not in tiers and "CLOUD_CDP" not in tiers
    assert "CLOUD_MINIMAX" in tiers                                       # the HELM-201 lane stays
    dangling = [(c, k, v[k]) for c, v in routes["classifications"].items() for k in ("local_tier", "cloud_tier")
                if v.get(k) and v[k] not in tiers]
    assert dangling == []
    assert not [c for c, v in routes["classifications"].items() if "cloud_tier" in v]


# ============================================================ S-11 HELM-277 contig breaker vs generation timeout
import test_helm266_contig_gate as _t266


@pytest.fixture
def cg(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    events = []
    ns = _t266._load(events)
    ns["_events"] = events
    return ns


def _cold_admit(cg):
    fleet = _t266._Ollamas(**{"127.0.0.1:11434": {}, "127.0.0.1:11535": {}})
    kern = _t266._Kernel(_t266._bi(o9=64))
    clk = _t266._Clock()
    assert _t266._gate(cg, _t266.HEAVY, base_url=None, fleet=fleet, kern=kern, clock=clk)[0]
    return clk


def test_s11_generation_timeout_does_not_open_the_breaker(cg):
    clk = _cold_admit(cg)
    cg["_contig_load_done"](None, _t266.HEAVY, 502, clock=clk, error_id="HELM-OLLAMA-CALL-TIMEOUT",
                            error="ollama_unreachable: timed out")
    done = _t266._ev(cg, "contig_load_done")[0]
    assert done["failed"] is False and done["failure_kind"] == "generation_timeout" and done["tracked"] is True
    assert cg["_CONTIG_STATE"]["load_failures_total"] == 0 and cg["_CONTIG_STATE"]["consecutive_failures"] == 0
    assert cg["_CONTIG_STATE"]["backoff_until_mono"] is None and cg["_CONTIG_STATE"]["inflight"] is None   # loader freed
    clk2 = _cold_admit(cg)
    cg["_contig_load_done"](None, _t266.HEAVY, 502, clock=clk2, error_id=None, error="ollama_bad_response: non-JSON body (x)")
    assert _t266._ev(cg, "contig_load_done")[1]["failure_kind"] == "bad_response"
    assert cg["_CONTIG_STATE"]["load_failures_total"] == 0


def test_s11_a_load_timeout_is_still_a_load_failure(cg):
    clk = _cold_admit(cg)
    cg["_contig_load_done"](None, _t266.HEAVY, 502, clock=clk, error_id="HELM-OLLAMA-LOAD-TIMEOUT", error="ollama_unreachable: x")
    done = _t266._ev(cg, "contig_load_done")[0]
    assert done["failed"] is True and done["failure_kind"] == "load"
    assert cg["_CONTIG_STATE"]["load_failures_total"] == 1 and cg["_CONTIG_STATE"]["backoff_until_mono"] is not None


def test_fn3_memory_wait_hold_at_implicit_max_is_released_not_refused():
    import test_lounge_hold as _tlh
    ns = _tlh._hold_ns(conf={"HELM_LOUNGE_HOLD_IMPLICIT_MAX_S": "0.3"})
    ns["_lounge_hold_thread_alive"] = lambda: True
    payload = _tlh._payload(agent="example-memory")
    body = dict(_tlh.DEFER, memory_caller_wait=True)
    e = ns["_lounge_hold_entry"](payload, "memfit", body, "qwen:35b", None, None, "example-memory", 3, None, None)
    assert e["memory_wait"] is True
    assert ns["_lounge_hold_wait"](payload, e, poll_s=0.02) is None            # released, never a 503
    assert [x["event"] for x in ns["_events"]].count("memfit_memory_wait_expired") == 1
    # the re-entry has no hold budget left, so memfit admits-and-logs (S-17 path) instead of refusing
    mf = _t292._load([])
    mf["_events"] = []
    ms = _t292._memstat(swap_free=0.1)
    assert _mem_admit(mf, _t292.GEMMA, "example-memory-core-search", ms, 43.6, hold_ok=False) == (True, None, False)
    # a NON-memory caller still ends 503 at the cap (unchanged)
    ns2 = _tlh._hold_ns(conf={"HELM_LOUNGE_HOLD_IMPLICIT_MAX_S": "0.3"})
    ns2["_lounge_hold_thread_alive"] = lambda: True
    p2 = _tlh._payload()
    e2 = ns2["_lounge_hold_entry"](p2, "memfit", dict(_tlh.DEFER), "qwen:35b", None, None, "p5-app", 5, None, None)
    assert ns2["_lounge_hold_wait"](p2, e2, poll_s=0.02)[0] == 503


def test_fn4_opt_in_rows_match_exact_or_prefix_never_rows_stay_substring(mm):
    pm = mm["_priorities"]["cloud_policy"]
    pm.update({"ui": "shared:minimax", "helm": "shared:minimax", "embed": "never"})
    f = mm["_cloud_policy_for"]
    assert f(["ui"]) == ("shared:minimax", "priorities")
    assert f(["helm-bench-x"]) == ("shared:minimax", "priorities")          # <token>- prefix
    assert f(["helm_warm"]) == ("shared:minimax", "priorities")             # <token>_ prefix
    assert f(["my-ui-test"]) == ("never", "default")                        # no inherited opt-in
    assert f(["build"]) == ("never", "default")                             # `ui` is a substring of "build"; still no
    assert f(["example-grader-embed"]) == ("never", "priorities")                   # never rows keep substring matching
    assert f(["helm-bench-x", "example-grader-embed"]) == ("never", "priorities")   # never on ANY identity wins


def test_fn5_overlay_opt_ins_are_in_extra_cloud_policy_and_emitted():
    import yaml
    sync = _sync()
    ov = yaml.safe_load((_ROOT / "telemetry" / "helm_priorities_overlay.yaml.example").read_text())
    for k in ("example-cloud-test", "example-crawler-legacy-frontier", "example-graph"):
        assert ov["extra_cloud_policy"][k] == "shared:minimax"
    rows = [{"system_key": k, "default_priority": 6, "never_cloud": True, "cloud_policy": "never"}
            for k in ("example-memory", "example-memory-search", "example-memory-augment", "example-memory-v2", "example-memory-chain", "example-memory-bridge")]
    doc = yaml.safe_load(sync.generate_yaml(rows, ov))
    for k in ("example-cloud-test", "example-crawler-legacy-frontier", "example-graph"):
        assert doc["cloud_policy"][k] == "shared:minimax"
