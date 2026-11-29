"""HELM-148 tests: the single cloud gate (the operator rulings 20260913, binding).

RULE: a request may reach ANY cloud path only if ALL hold:
  1. its REGISTERED priority (helm-priorities / census) is P1 or P2 — a request
     body priority never counts (fix round 20260913); unregistered = local;
  2. the operator has GIVEN it cloud (census llm_access grant with CLOUD_MASTER, or the operator's
     /cloudok escape approval, which unlocks :free tiers only);
  3. it is not never_cloud (request body flag, or census registration).
P3 and lower NEVER reach cloud, even with a grant or an approval.

SAFETY (same harness pattern as test_helm114_isolation.py): the proxy module is
NEVER imported. The gate, dispatch(), the escape decision and the fallback loop
are extracted from the repo source with `ast` and exec'd in an isolated
namespace. Every provider call (OpenRouter, claude_code enqueue, ollama) and the
PRESI Telegram approval are stubs that RECORD calls; nothing reaches the network,
nothing is sent to Telegram, no port is bound, no live config is read.

Run:  python3 -m pytest /srv/helm/tests/test_helm148_cloud_gate.py -q
"""
import ast
import json
import os
import time as _time  # ST-004 d0: _wr_wait_record inside dispatch() uses time.monotonic()
from pathlib import Path

import pytest
from _proxy_paths import add_proxy_paths  # noqa: E402

_SRC = Path(os.environ.get("HELM148_SRC") or
            (Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"))

_WANTED_FUNCS = {
    "_spark_only_enabled", "_warn_alias_once", "_cc_job_dir_default", "_provider_class", "_cloud_priority_ok",
    "_priority_registration", "_resolve_priority", "_never_cloud_flag",
    "_never_cloud_registered", "_resolve_never_cloud", "_agent_is_crm_caller", "_conf_csv",
    "_is_embedder_model", "_agent_is_blocked_caller", "_tier_is_free_cloud",
    "_free_cloud_tier_available", "_strip_reserved_grant_keys", "_cloud_eligibility",
    "_cloud_gate", "_log_cloud_refusal", "_cloud_escape_decision", "dispatch",
    "escape_relax_allowed", "_tier_modality_of", "_cloud_master_enabled",
    "_dispatch_with_fallback",
    "_tier_ollama_base",  # HELM-219: dispatch() resolves the tier's optional base_url
    # ST-004 d0: dispatch()/_dispatch_with_fallback call these around admit()
    "_wr_wait_reset", "_wr_wait_record", "_wr_wait_fields",
    "_lane_aging_floor",  # ST-004 D2: dispatch() passes it to admit()
    "_agent_is_sovereignty_blocked",  # HELM-201: (a)+(b) of _agent_is_blocked_caller, shared with the MiniMax gate
}
_WANTED_CONSTS = {
    "_WR_PAYLOAD_KEYS", "_LANE_AGING_FLOOR", "_LANE_AGING_FAULT_LOGGED",  # ST-004 D2
    "_SPARK_ONLY_TRUTHY", "_alias_warned", "_CC_JOB_DIR_FALLBACK", "_CLOUD_PROVIDERS", "_NEVER_CLOUD_FALSE", "_NEVER_CLOUD_TRUE",
    "_CLOUD_ESCAPE_SOVEREIGNTY_BLOCK", "_CRM_IDENTITY_TOKENS", "_PINNED_LOCAL_TOKENS_DEFAULT",  # HELM-208
    "_RESERVED_GRANT_KEYS", "_CLOUD_MODALITIES", "_FORGE_MODALITY", "_CLOUD_MASTER_TRUTHY",
    "_PAID_MODALITY", "MODEL_SMALL", "MODEL_FULL", "CTX_THRESHOLD",
    "_ISOLATION_ERROR", "_ISOLATION_OFF_ERROR", "_THERMAL_DEFER_ERROR",
    "_THERMAL_HOLD_ERROR",  # HELM-178: terminal 503 in _dispatch_with_fallback
}

PROMPT_MARKER = "PROMPT-TEXT-MUST-NEVER-BE-LOGGED-7f3a"

FREE = {"key": "CLOUD_FREE", "provider": "openrouter",
        "model": "nvidia/nemotron-3-nano-30b-a3b:free", "modality": "free"}
PAID = {"key": "CLOUD_PREMIUM", "provider": "openrouter",
        "model": "nvidia/nemotron-3-super-120b-a12b:free", "modality": "paid"}
LOCAL = {"key": "LOCAL_MID", "provider": "ollama", "model": "gemma-local"}
FORCED = {"provider": "openrouter", "model": "some/model:free"}  # forced chain: no modality tag
CLAUDE = {"provider": "claude_code", "model": None}


class _WR:
    def __init__(self, admit_ok=True):
        self.admit_ok = admit_ok
        self.released = 0
        self.aging_step_s = 0.0   # ST-004 D2: aging off in the fake (read by _lane_aging_floor)

    def admit(self, model, priority, timeout=None, **kw):  # ST-004 D2 (review L-02): aging kwargs
        return self.admit_ok

    def release(self, model):
        self.released += 1

    def snapshot(self):
        return {}


def _load(monkeypatch):
    for k in ("USE_SPARK_LLMS_ONLY",):
        monkeypatch.delenv(k, raising=False)
    tree = ast.parse(_SRC.read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    missing = _WANTED_FUNCS - got
    assert not missing, f"missing from {_SRC}: {sorted(missing)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events, calls = [], []
    state = {"gate_open": True, "approve": True, "tokens": []}

    def _rec(name, status=200):
        def f(*a, **kw):
            calls.append(name)
            return status, {"ok": True, "via": name}
        return f

    ns = {
        "__name__": "helm148_test_ns", "os": os, "json": json, "Path": Path,
        "_conf": {"CLOUD_MASTER": "1", "HELM_PINNED_LOCAL_TOKENS": "example-cabinet,example-dispatcher"},
        "_routes": {
            "spark_only": False,
            "abliterated_only": {"agent_substrings": ["vp-", "example-cabinet", "example-ops"]},
            "tiers": {"CLOUD_FREE": FREE, "CLOUD_PREMIUM": PAID, "LOCAL_MID": LOCAL},
        },
        "_priorities": {
            "_default": 6,
            "map": {"urgent-app": 2, "top-app": 1, "example-grader-quality": 3, "bulk-app": 4,
                    "p5-app": 5, "p6-app": 6, "p7-app": 7,
                    "example-memory": 2, "example-memory-index-canon": 2,
                    # registered P1/P2 so the deleted name-substring grant is
                    # tested on its own, past the priority clause:
                    "operator": 1, "person-cli": 2, "person-bot": 1},
            "aliases": {},
            "never_cloud": ["example-memory", "example-memory-search", "example-memory-augment", "example-memory-index", "embed"],
        },
        "log_line": lambda ev: events.append(dict(ev)),
        "_gate_enabled": lambda: state["gate_open"],
        "_ask_presi_cloud_approval": lambda token, model, agent_id: (
            calls.append("presi_approval") or state["tokens"].append(token) or state["approve"]),
        "_call_openrouter": _rec("openrouter"),
        "_call_openrouter_free_rotation": _rec("openrouter_free_rotation"),
        "_enqueue_claude_code": _rec("claude_code_enqueue", 202),
        "_call_ollama": _rec("ollama"),
        "_isolation_admit": lambda *a, **kw: None,
        "_count_tokens": lambda p: 0,
        "_live_track_start": lambda *a: None,
        "_live_track_admitted": lambda *a: None,
        "_live_track_done": lambda *a: None,
        "_thermal_update": lambda: None,
        # HELM-178 box-wide gate: always admits here (the gate has its own tests).
        "_thermal_slot_acquire": lambda *a, **kw: (object(), None),
        "_thermal_slot_release": lambda tok: None,
        "_thermal_hold_headers": lambda body: {},
        "_pressure_state": lambda: {"thermal_state": "GREEN"},
        "_thermal_defer_decision": lambda *a: False,
        "_WAITING_ROOM": _WR(True),
        "identify": lambda b, f: {"agent_id": f},
        "time": _time,  # ST-004 d0: _wr_wait_record measures with time.monotonic()
        # _dispatch_with_fallback collaborators
        "budget_gates_tier": lambda *a: (False, None),
        "_run_spend": {}, "_prices": {},
        "_is_cc_enqueue_receipt": lambda s, r: False,
        "_cc_caller_wants_async": lambda p: False,
        "_extract_usage": lambda *a: {},
        "estimate_paid_cost_usd": lambda *a: 0.0,
        "_run_spend_add": lambda *a: 0.0,
        "_is_free_cap_exhausted": lambda *a: False,
    }
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent (test_helm114)
    ns["_events"], ns["_calls"], ns["_state"] = events, calls, state
    return ns


@pytest.fixture
def ns(monkeypatch):
    return _load(monkeypatch)


def _payload(agent_id="urgent-app", priority=2, grant=None, **extra):
    p = {"agent_id": agent_id, "messages": [{"role": "user", "content": PROMPT_MARKER}]}
    if priority is not None:
        p["priority"] = priority
    if grant == "llm_access":
        p["_effective_llm_access"] = ["free", "paid", "FORGE"]
    elif grant == "escape":
        p["_cloud_escape_approved"] = True
    p.update(extra)
    return p


def _refusals(ns):
    return [e for e in ns["_events"] if e.get("event") == "cloud_gate_refused"]


def _cloud_calls(ns):
    return [c for c in ns["_calls"] if c != "ollama" and c != "presi_approval"]


def _assert_refused(ns, status, body, reason):
    assert status == 503, body
    assert body.get("reason") == reason, body
    assert not _cloud_calls(ns), ns["_calls"]
    r = _refusals(ns)
    assert r and r[-1]["reason"] == reason
    assert PROMPT_MARKER not in json.dumps(ns["_events"])


def _dispatch(ns, tier, payload, agent_id=None):
    ctx = {"agent_id": agent_id if agent_id is not None else payload.get("agent_id")}
    return ns["dispatch"](dict(tier), payload, _monitor_ctx=ctx)


# ==========================================================================
# The ticket's required cases
# ==========================================================================

def test_p1_without_grant_stays_local(ns):
    st, body = _dispatch(ns, FREE, _payload("top-app", 1))
    _assert_refused(ns, st, body, "no_cloud_grant")
    assert body["error"] == "cloud_requires_human_escape"   # pre-HELM-148 code kept


def test_p1_without_grant_is_served_by_the_local_tier(ns):
    st, body, tier, _spec, _n = ns["_dispatch_with_fallback"](
        [("CLOUD_FREE", FREE), ("LOCAL_MID", LOCAL)], _payload("top-app", 1), "t", "top-app")
    assert st == 200 and tier == "LOCAL_MID"
    assert ns["_calls"] == ["ollama"]


def test_p2_with_llm_access_grant_reaches_cloud(ns):
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 2, grant="llm_access"))
    assert st == 200 and ns["_calls"] == ["openrouter_free_rotation"]
    ok = [e for e in ns["_events"] if e.get("grant") == "app_llm_access"]
    assert ok and ok[0]["event"] == "cloud_escape_relaxed"


def test_p2_with_escape_approval_reaches_cloud(ns):
    st, _ = _dispatch(ns, FREE, _payload("urgent-app", 2, grant="escape"))
    assert st == 200 and ns["_calls"] == ["openrouter_free_rotation"]


def test_llm_access_grant_needs_cloud_master(ns):
    ns["_conf"]["CLOUD_MASTER"] = "0"
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 2, grant="llm_access"))
    _assert_refused(ns, st, body, "no_cloud_grant")


@pytest.mark.parametrize("agent", ["example-grader-quality", "bulk-app", "p5-app", "p6-app", "p7-app"])
@pytest.mark.parametrize("grant", ["llm_access", "escape"])
def test_p3_and_lower_never_reach_cloud_even_with_a_grant(ns, agent, grant):
    # the request even CLAIMS P1: registered P3..P7 still stays local
    st, body = _dispatch(ns, FREE, _payload(agent, 1, grant=grant))
    _assert_refused(ns, st, body, "priority_not_p1_p2")
    assert body["error"] == "cloud_gate_refused"


def test_p4_with_telegram_approval_stays_local_and_operator_is_not_paged(ns):
    ns["_state"]["approve"] = True           # the operator WOULD approve if asked
    payload = _payload("bulk-app", 4, token="tok")
    assert ns["_cloud_escape_decision"](payload, "gemma-local", LOCAL) == "local"
    assert "presi_approval" not in ns["_calls"]
    assert _refusals(ns)[-1]["reason"] == "priority_not_p1_p2"
    assert _refusals(ns)[-1]["stage"] == "escape"


def test_p4_wr_timeout_end_to_end_is_served_locally(ns):
    ns["_WAITING_ROOM"].admit_ok = False     # force the WaitingRoom-timeout escape path
    st, body, tier, _s, _n = ns["_dispatch_with_fallback"](
        [("LOCAL_MID", LOCAL), ("CLOUD_FREE", FREE)], _payload("bulk-app", 4), "t", "bulk-app")
    assert st == 200 and tier == "LOCAL_MID"
    assert ns["_calls"] == ["ollama"]        # no approval request, no cloud call


_WR_TIMEOUT_OFF = ("HELM-195c (decision 20261005): WaitingRoom.admit() no longer times out, so the "
                   "wr_timeout_spill 504 / cloud-escape path in dispatch() is commented out "
                   "(helm-proxy-v2.py 'Every WaitingRoom-TIMEOUT outcome below is OFF'). "
                   "Re-enable with that path.")


@pytest.mark.skip(reason=_WR_TIMEOUT_OFF)
def test_p2_wr_timeout_with_telegram_approval_spills_to_cloud(ns):
    ns["_WAITING_ROOM"].admit_ok = False
    st, body, tier, _s, _n = ns["_dispatch_with_fallback"](
        [("LOCAL_MID", LOCAL), ("CLOUD_FREE", FREE)], _payload("urgent-app", 2), "t", "urgent-app")
    assert st == 200 and tier == "CLOUD_FREE"
    assert ns["_calls"] == ["presi_approval", "openrouter_free_rotation"]


@pytest.mark.skip(reason=_WR_TIMEOUT_OFF)
def test_p2_wr_timeout_without_approval_stays_local(ns):
    ns["_WAITING_ROOM"].admit_ok = False
    ns["_state"]["approve"] = False
    st, body, tier, _s, _n = ns["_dispatch_with_fallback"](
        [("LOCAL_MID", LOCAL), ("CLOUD_FREE", FREE)], _payload("urgent-app", 2), "t", "urgent-app")
    assert tier == "LOCAL_MID" and "openrouter_free_rotation" not in ns["_calls"]
    assert _refusals(ns)[-1]["reason"] == "no_operator_approval"


@pytest.mark.parametrize("flag", [True, "true", "yes", "1", 1, "maybe", ["x"]])
def test_never_cloud_request_field_stays_local(ns, flag):
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 1, grant="llm_access", never_cloud=flag))
    _assert_refused(ns, st, body, "never_cloud_request")


@pytest.mark.parametrize("flag", [False, None, "false", "no", "0", 0, ""])
def test_never_cloud_false_values_do_not_block(ns, flag):
    st, _ = _dispatch(ns, FREE, _payload("urgent-app", 1, grant="llm_access", never_cloud=flag))
    assert st == 200


def test_never_cloud_registration_stays_local(ns):
    st, body = _dispatch(ns, FREE, _payload("example-memory-index-canon", 1, grant="llm_access"))
    _assert_refused(ns, st, body, "never_cloud_registered")


def test_registered_never_cloud_cannot_opt_out_with_request_false(ns):
    assert ns["_resolve_never_cloud"]("example-memory", False) is True
    assert ns["_resolve_never_cloud"]("example-memory", "false") is True
    st, body = _dispatch(ns, FREE, _payload("example-memory", 1, grant="escape", never_cloud=False))
    _assert_refused(ns, st, body, "never_cloud_registered")


def test_resolve_never_cloud_fails_closed_on_malformed(ns):
    assert ns["_resolve_never_cloud"]("urgent-app", "maybe") is True
    assert ns["_resolve_never_cloud"]("urgent-app", None) is False
    assert ns["_resolve_never_cloud"]("urgent-app", "false") is False


@pytest.mark.parametrize("registered", ["high", "P1", True, False, 1.5, 0, 8, -1, [], {}])
def test_malformed_registered_priority_stays_local(ns, registered):
    ns["_priorities"]["map"]["odd-app"] = registered
    st, body = _dispatch(ns, FREE, _payload("odd-app", 1, grant="llm_access"))
    _assert_refused(ns, st, body, "priority_not_p1_p2")


@pytest.mark.parametrize("prio", [1, 2, "1", None, "junk"])
def test_unregistered_caller_stays_local_whatever_it_claims(ns, prio):
    st, body = _dispatch(ns, FREE, _payload("nobody-registered", prio, grant="llm_access"))
    _assert_refused(ns, st, body, "priority_not_registered")


def test_default_misconfigured_to_p2_does_not_count(ns):
    ns["_priorities"]["_default"] = 2
    st, body = _dispatch(ns, FREE, _payload("nobody-registered", None, grant="llm_access"))
    _assert_refused(ns, st, body, "priority_not_registered")


def test_request_p1_with_registered_p3_stays_local(ns):
    """the operator decision 20260913 (blank check, reversible): only the registered
    priority counts toward cloud."""
    st, body = _dispatch(ns, FREE, _payload("example-grader-quality", 1, grant="llm_access"))
    _assert_refused(ns, st, body, "priority_not_p1_p2")
    ns["_calls"].clear()
    st, body = _dispatch(ns, FREE, _payload("example-grader-quality", 1, grant="escape"))
    _assert_refused(ns, st, body, "priority_not_p1_p2")


def test_request_priority_does_not_block_a_registered_p2(ns):
    # a body priority is scheduling-only in both directions for the cloud decision
    st, _ = _dispatch(ns, FREE, _payload("urgent-app", 6, grant="llm_access"))
    assert st == 200


def test_registered_p2_without_explicit_priority_counts(ns):
    st, _ = _dispatch(ns, FREE, _payload("urgent-app", None, grant="llm_access"))
    assert st == 200


def test_string_and_integral_float_registered_priorities_parse(ns):
    for reg in ("2", " 1 ", 2.0):
        ns["_calls"].clear()
        ns["_priorities"]["map"]["str-app"] = reg
        st, _ = _dispatch(ns, FREE, _payload("str-app", None, grant="llm_access"))
        assert st == 200, reg


# ==========================================================================
# Pre-existing hard blocks keep holding
# ==========================================================================

def test_embedder_stays_local(ns):
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 1, grant="llm_access",
                                            model="nomic-embed-text"))
    _assert_refused(ns, st, body, "embedder")
    assert ns["_cloud_escape_decision"](_payload("urgent-app", 1), "mxbai-embed-large", LOCAL) == "local"
    assert "presi_approval" not in ns["_calls"]


@pytest.mark.parametrize("agent", ["example-cabinet-president", "vp-tech", "example-ops-v1"])
def test_team_abliterated_stays_local(ns, agent):
    st, body = _dispatch(ns, FREE, _payload(agent, 1, grant="escape"))
    _assert_refused(ns, st, body, "blocked_caller")


@pytest.mark.parametrize("agent", ["example_crm-sync", "crm-bot", "tg-crm", "crm"])
def test_sovereignty_crm_stays_local(ns, agent):
    st, body = _dispatch(ns, FREE, _payload(agent, 1, grant="llm_access"))
    _assert_refused(ns, st, body, "blocked_caller")


def test_blocked_monitor_identity_refuses_even_if_payload_id_is_clean(ns):
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 1, grant="llm_access"),
                         agent_id="example-memory")
    _assert_refused(ns, st, body, "never_cloud_registered")


def test_no_agent_id_stays_local(ns):
    p = _payload("urgent-app", 1, grant="llm_access")
    del p["agent_id"]
    st, body = ns["dispatch"](dict(FREE), p, _monitor_ctx={})
    _assert_refused(ns, st, body, "no_agent_id")


def test_spark_only_blocks_before_the_gate(ns):
    ns["_routes"]["spark_only"] = True
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 1, grant="llm_access"))
    assert st == 503 and body["error"] == "spark_only_mode" and not _cloud_calls(ns)
    ok, reason, _ = ns["_cloud_eligibility"](_payload("urgent-app", 1), ["urgent-app"])
    assert (ok, reason) == (False, "spark_only")


def test_panic_gate_blocks(ns):
    ns["_state"]["gate_open"] = False
    st, body = _dispatch(ns, FREE, _payload("urgent-app", 1, grant="llm_access"))
    assert st == 503 and body["error"] == "outbound_gate_closed" and not _cloud_calls(ns)


def test_escape_token_never_unlocks_paid(ns):
    st, body = _dispatch(ns, PAID, _payload("top-app", 1, grant="escape"))
    _assert_refused(ns, st, body, "escape_token_not_free_tier")
    assert any(e["event"] == "escape_token_paid_overgrant_blocked" for e in ns["_events"])


# ==========================================================================
# Every cloud provider shape goes through the same gate
# ==========================================================================

def test_forced_cloud_model_is_gated(ns):
    st, body = _dispatch(ns, FORCED, _payload("bulk-app", 1, grant="escape"))
    _assert_refused(ns, st, body, "priority_not_p1_p2")
    ns["_calls"].clear()
    st, _ = _dispatch(ns, FORCED, _payload("urgent-app", 2, grant="escape"))
    assert st == 200 and ns["_calls"] == ["openrouter"]      # untagged :free forced model


def test_escape_approval_never_unlocks_non_free_forced_model(ns):
    st, body = _dispatch(ns, {"provider": "openrouter", "model": "vendor/paid-model"},
                         _payload("urgent-app", 2, grant="escape"))
    _assert_refused(ns, st, body, "escape_token_not_free_tier")


def test_escape_approval_never_unlocks_claude_code(ns):
    """Fix round item 5: /cloudok promises ":free" cloud; claude_code is not that."""
    st, body = _dispatch(ns, CLAUDE, _payload("top-app", 1, grant="escape"))
    _assert_refused(ns, st, body, "escape_token_not_free_tier")
    assert "claude_code_enqueue" not in ns["_calls"]
    ns["_calls"].clear()
    st, body = _dispatch(ns, CLAUDE, _payload("urgent-app", 2))
    _assert_refused(ns, st, body, "no_cloud_grant")
    ns["_calls"].clear()
    st, body = _dispatch(ns, CLAUDE, _payload("p5-app", 1, grant="escape"))
    _assert_refused(ns, st, body, "priority_not_p1_p2")


def test_tier_is_free_cloud(ns):
    f = ns["_tier_is_free_cloud"]
    assert f(FREE) is True and f(FORCED) is True
    assert f(PAID) is False and f(CLAUDE) is False and f(LOCAL) is False
    assert f({"provider": "openrouter", "model": "x:free", "modality": "bogus"}) is False
    assert f({"provider": "openrouter", "model": "x", "modality": "free"}) is False
    assert f({"provider": "cdp", "model": "x:free", "modality": "free"}) is False


def test_unknown_provider_is_gated(ns):
    st, body = _dispatch(ns, {"provider": "cdp", "model": "x", "modality": "cdp"},
                         _payload("urgent-app", 1))
    _assert_refused(ns, st, body, "no_cloud_grant")


def test_local_tier_is_never_touched_by_the_gate(ns):
    st, _ = _dispatch(ns, LOCAL, _payload("bulk-app", 7))
    assert st == 200 and ns["_calls"] == ["ollama"] and not _refusals(ns)


@pytest.mark.parametrize("agent", ["operator", "person-cli", "person-bot"])
def test_self_named_operator_cannot_grant_itself_cloud(ns, agent):
    """review FIX-NOW-1 regression: agent_id "operator" (or containing
    a person name) + priority 1 + allow_cloud_on_delay + WaitingRoom timeout reached
    CLOUD_FREE without the operator. Now: the operator is asked, the operator denies => local."""
    ns["_state"]["approve"] = False
    p = _payload(agent, 1, allow_cloud_on_delay=True)
    assert ns["_cloud_escape_decision"](dict(p), "gemma-local", LOCAL) == "local"
    assert ns["_calls"] == ["presi_approval"]
    ns["_calls"].clear()
    ns["_WAITING_ROOM"].admit_ok = False
    st, body, tier, _s, _n = ns["_dispatch_with_fallback"](
        [("LOCAL_MID", LOCAL), ("CLOUD_FREE", FREE)], p, "t", agent)
    assert tier == "LOCAL_MID" and "openrouter_free_rotation" not in ns["_calls"]


def test_unregistered_operator_claiming_p1_never_pages_operator(ns):
    ns["_priorities"]["map"].pop("operator")
    p = _payload("operator", 1, allow_cloud_on_delay=True)
    assert ns["_cloud_escape_decision"](p, "gemma-local", LOCAL) == "local"
    assert "presi_approval" not in ns["_calls"]
    assert _refusals(ns)[-1]["reason"] == "priority_not_registered"


def test_name_substring_grant_is_gone_from_source():
    src = _SRC.read_text()
    assert "_agent_is_human_operator" not in src
    assert "_HUMAN_OPERATORS" not in src
    tree = ast.parse(src)
    esc = next(n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "_cloud_escape_decision")
    code = esc.body[1:] if (esc.body and isinstance(esc.body[0], ast.Expr)) else esc.body  # skip docstring
    consts = {n.value for stmt in code for n in ast.walk(stmt) if isinstance(n, ast.Constant)}
    assert "allow_cloud_on_delay" not in consts
    assert not any(isinstance(n, ast.Constant) and n.value == "token"
                   for stmt in code for n in ast.walk(stmt))


def test_escape_never_forwards_a_request_token(ns):
    p = _payload("urgent-app", 2, token="../../home/someone/.openclaw/openclaw")
    assert ns["_cloud_escape_decision"](p, "gemma-local", LOCAL) == "spill"
    assert ns["_state"]["tokens"] == [None]


# ==========================================================================
# Forged grants and logging hygiene
# ==========================================================================

def test_strip_reserved_grant_keys(ns):
    body = {"agent_id": "a", "_cloud_escape_approved": True, "_effective_llm_access": ["free"],
            "_paid_approved": True, "_semantic_model": "helm/large", "priority": 1}
    assert ns["_strip_reserved_grant_keys"](body) == [
        "_cloud_escape_approved", "_effective_llm_access", "_paid_approved"]
    assert body == {"agent_id": "a", "_semantic_model": "helm/large", "priority": 1}
    assert ns["_strip_reserved_grant_keys"]([1, 2]) == []
    assert ns["_strip_reserved_grant_keys"]({}) == []


def _method(tree, cls_name, meth):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == meth:
                    return item
    raise AssertionError(f"{meth} not found")


def test_do_post_strips_forged_grants_before_any_handler():
    tree = ast.parse(_SRC.read_text())
    do_post = _method(tree, None, "do_POST")
    order = [n for n in ast.walk(do_post) if isinstance(n, ast.Call)]
    names = []
    for c in order:
        f = c.func
        names.append(f.id if isinstance(f, ast.Name) else getattr(f, "attr", ""))
    assert "_strip_reserved_grant_keys" in names
    strip_line = next(c.lineno for c in order
                      if getattr(c.func, "id", "") == "_strip_reserved_grant_keys")
    handler_lines = [c.lineno for c in order if getattr(c.func, "attr", "").startswith("_handle_")]
    assert handler_lines and strip_line < min(handler_lines)


def test_every_provider_call_site_is_inside_dispatch():
    """Static guard: a new code path that calls a cloud provider directly (not via
    dispatch(), which runs _cloud_gate) fails here."""
    tree = ast.parse(_SRC.read_text())
    provider_fns = {"_call_openrouter", "_call_openrouter_free_rotation", "_enqueue_claude_code",
                    "_call_minimax"}  # HELM-201: MiniMax is a provider call site too
    allowed_parents = {"dispatch", "_call_openrouter_free_rotation"}
    offenders = []
    for top in tree.body:
        scopes = [top] if isinstance(top, ast.FunctionDef) else (
            [n for n in top.body if isinstance(n, ast.FunctionDef)] if isinstance(top, ast.ClassDef) else [])
        for fn in scopes:
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id in provider_fns and fn.name not in allowed_parents):
                    offenders.append((fn.name, node.func.id, node.lineno))
    assert not offenders, offenders
    disp = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    assert any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_cloud_gate"
               for n in ast.walk(disp))
    esc = next(n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "_cloud_escape_decision")
    assert any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_cloud_eligibility"
               for n in ast.walk(esc))


def test_every_refusal_logs_a_reason_and_no_prompt(ns):
    cases = [
        (FREE, _payload("top-app", 1)),
        (FREE, _payload("bulk-app", 1, grant="llm_access")),
        (FREE, _payload("urgent-app", 1, grant="llm_access", never_cloud=True)),
        (FREE, _payload("example-memory-index-canon", 1, grant="llm_access")),
        (FREE, _payload("nobody-registered", 1, grant="llm_access")),
        (FREE, _payload("example-cabinet-x", 1, grant="escape")),
        (PAID, _payload("top-app", 1, grant="escape")),
    ]
    for tier, p in cases:
        before = len(_refusals(ns))
        st, _ = _dispatch(ns, tier, p)
        assert st == 503
        r = _refusals(ns)
        assert len(r) == before + 1 and r[-1]["reason"] and r[-1]["stage"] == "dispatch"
    blob = json.dumps(ns["_events"])
    assert PROMPT_MARKER not in blob
    assert "messages" not in blob


# ==========================================================================
# review FIX-NOW-2 + defect-class sweep: request data never becomes a path
# ==========================================================================

_PATH_FUNCS = {"_ask_presi_cloud_approval", "_safe_approval_token", "_path_directly_within",
               "_cloud_approval_dir", "_enqueue_claude_code", "_dispatch_with_fallback",
               "_wr_wait_reset", "_cc_job_dir_default"}  # ST-004 d0: called at the top of _dispatch_with_fallback
_PATH_CONSTS = {"_APPROVAL_TOKEN_RE", "_CC_JOB_DIR_FALLBACK", "_CC_JOB_ID_RE", "_CLOUD_APPROVAL_DIR_DEFAULT",
                "_CLOUD_APPROVAL_POLL_INTERVAL_S", "_PAID_MODALITY",
                "_ISOLATION_ERROR", "_ISOLATION_OFF_ERROR",
                "_THERMAL_DEFER_ERROR", "_THERMAL_HOLD_ERROR",  # HELM-178
                "_WR_PAYLOAD_KEYS"}  # ST-004 D2: _wr_wait_reset iterates it


def _load_path_ns(tmp_path, monkeypatch, send_ok=False):
    import re as _re
    import time as _time
    import uuid as _uuid
    from datetime import datetime as _dt, timezone as _tz
    tree = ast.parse(_SRC.read_text())
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in _PATH_FUNCS)
            or (isinstance(n, ast.Assign)
                and {t.id for t in n.targets if isinstance(t, ast.Name)} & _PATH_CONSTS)]
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events, sent = [], []
    approvals = tmp_path / "approvals"
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("HELM_CLOUD_APPROVAL_DIR", str(approvals))

    class _WRT:
        admit_timeout = 180.0

    ns = {"re": _re, "time": _time, "uuid": _uuid, "json": json, "os": os, "Path": Path,
          "datetime": _dt, "timezone": _tz,
          "_conf": {}, "_routes": {"claude_code": {"job_dir": str(jobs)}},
          "_CLOUD_ESCAPE_APPROVAL_WINDOW_S": 0.0, "_WAITING_ROOM": _WRT(),
          "log_line": lambda ev: events.append(dict(ev)),
          "_tg_send_presi": lambda text: sent.append(text) or send_ok,
          "budget_gates_tier": lambda *a: (False, None), "_run_spend": {}, "_prices": {},
          "_is_cc_enqueue_receipt": lambda s, r: s == 202,
          "_cc_caller_wants_async": lambda p: False,
          "_extract_usage": lambda *a: {}, "estimate_paid_cost_usd": lambda *a: 0.0,
          "_run_spend_add": lambda *a: 0.0, "_is_free_cap_exhausted": lambda *a: False,
          "_tier_modality_of": lambda spec: spec.get("modality"),
          "identify": lambda b, f: {"agent_id": f},
          "_provider_class": lambda p, m: "x"}
    add_proxy_paths(ns)  # HELM-494: names the path defaults read
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 — harness precedent
    ns["_events"], ns["_sent"], ns["_approvals"], ns["_jobs"] = events, sent, approvals, jobs
    return ns


def _victim(tmp_path, name="victim.json"):
    v = tmp_path / name
    v.write_text("PRECIOUS")
    return v


@pytest.mark.parametrize("send_ok", [False, True])
@pytest.mark.parametrize("kind", ["traversal", "absolute", "bad_len", "upper_hex", "non_str"])
def test_approval_token_can_never_touch_a_file_outside_the_dir(tmp_path, monkeypatch, kind, send_ok):
    pns = _load_path_ns(tmp_path, monkeypatch, send_ok=send_ok)
    victim = _victim(tmp_path)
    token = {"traversal": "../victim", "absolute": str(tmp_path / "victim"),
             "bad_len": "abc", "upper_hex": "0123456789AB", "non_str": 1234}[kind]
    assert pns["_ask_presi_cloud_approval"](token, "m", "urgent-app") is False
    assert victim.read_text() == "PRECIOUS"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["approvals", "victim.json"]
    assert any(e["event"] == "approval_token_rejected" for e in pns["_events"])
    if send_ok:  # the message carries a generated token, never the caller's string
        assert str(token) not in pns["_sent"][0]


def test_valid_hex_token_is_used_inside_the_dir(tmp_path, monkeypatch):
    pns = _load_path_ns(tmp_path, monkeypatch, send_ok=True)
    assert pns["_safe_approval_token"]("0123456789ab") == "0123456789ab"
    pns["_ask_presi_cloud_approval"]("0123456789ab", "m", "a")
    assert "0123456789ab" in pns["_sent"][0]
    assert list(pns["_approvals"].iterdir()) == []          # cleaned up


def test_path_directly_within(tmp_path):
    pns = {"Path": Path}
    tree = ast.parse(_SRC.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_path_directly_within")
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "x", "exec"), pns)  # noqa: S102
    f = pns["_path_directly_within"]
    base = tmp_path / "d"
    base.mkdir()
    assert f(base, base / "ok.json") is True
    assert f(base, base / ".." / "x.json") is False
    assert f(base, tmp_path / "x.json") is False
    assert f(base, base / "sub" / "x.json") is False
    (base / "link").symlink_to(tmp_path)
    assert f(base, base / "link" / "x.json") is False


@pytest.mark.parametrize("job_id", ["../victim", "/abs/victim", "a/b", "..", "x" * 129, 42, ""])
def test_claude_code_job_id_can_never_become_an_outside_path(tmp_path, monkeypatch, job_id):
    pns = _load_path_ns(tmp_path, monkeypatch)
    victim = _victim(tmp_path)
    st, body = pns["_enqueue_claude_code"](None, {"job_id": job_id, "prompt": "p"})
    assert st == 202
    assert victim.read_text() == "PRECIOUS"
    written = list(pns["_jobs"].iterdir())
    assert len(written) == 1 and written[0].parent == pns["_jobs"]
    assert body["job_id"] != job_id


def test_claude_code_valid_job_id_is_kept(tmp_path, monkeypatch):
    pns = _load_path_ns(tmp_path, monkeypatch)
    st, body = pns["_enqueue_claude_code"](None, {"job_id": "cc-20260913_ok-1", "prompt": "p"})
    assert st == 202 and body["job_id"] == "cc-20260913_ok-1"
    assert (pns["_jobs"] / "cc-20260913_ok-1.json").exists()


def test_helm21_cleanup_never_unlinks_outside_the_job_dir(tmp_path, monkeypatch):
    pns = _load_path_ns(tmp_path, monkeypatch)
    victim = _victim(tmp_path)
    replies = iter([(202, {"status": "QUEUED", "job_id": "j", "path": str(victim)}),
                    (200, {"ok": True})])
    pns["dispatch"] = lambda spec, payload, _monitor_ctx=None: next(replies)
    st, *_ = pns["_dispatch_with_fallback"](
        [("CLAUDE_CODE", CLAUDE), ("LOCAL_MID", LOCAL)], {}, "t", "a")
    assert st == 200 and victim.read_text() == "PRECIOUS"


def test_bench_identities_are_never_cloud_in_the_priorities_overlay():
    yaml = pytest.importorskip("yaml")
    overlay = yaml.safe_load((_SRC.parent / "telemetry" / "helm_priorities_overlay.yaml.example").read_text())
    assert {"helm-bench", "helm_bench"} <= set(overlay["extra_never_cloud"])


# ==========================================================================
# HELM-178: a 503 THERMAL_HOLD on the local tier is TERMINAL — never cloud
# ==========================================================================

def test_thermal_hold_is_terminal_and_never_reaches_cloud(ns):
    hold = {"error": "THERMAL_HOLD", "thermal_state": "RED", "max_c": 95.1,
            "retry_after_ms": 15000}
    ns["_thermal_slot_acquire"] = lambda *a, **kw: (None, dict(hold))
    st, body, tier, _s, _n = ns["_dispatch_with_fallback"](
        [("LOCAL_MID", LOCAL), ("CLOUD_FREE", FREE)],
        _payload("urgent-app", 2, grant="llm_access"), "t", "urgent-app")
    assert st == 503 and body["error"] == "THERMAL_HOLD" and tier == "LOCAL_MID"
    assert ns["_calls"] == []                 # no ollama call, no cloud call
