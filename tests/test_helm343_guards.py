"""HELM-343: outbound model guards B1/B2 (GuardRunner) + the HELM 3.3 review FILEs folded in here
(FILE-2 CJK corpus rows, FILE-3 denylist visibility, FILE-4 null disables the audit, FILE-5 reload guard,
D-3 guard_unavailable not audited). Offline: local_route is a recording fake; nothing reaches HELM."""
from __future__ import annotations

import json
import re

import pytest

from _search_rig import ROOT, Rig, _b, _search_cfg
from lib.helm_search import handle
from lib.helm_search.config import parse_search_config
from lib import config_paths
from lib.helm_search.ctx import COUNTERS, build_ctx
from lib.helm_search.guards import (GUARD_AGENT_ID, GUARD_NUM_PREDICT, GuardRunner, VerdictCache, judge_b1, judge_b2,
                                    parse_json_object)

B1_PASS = {"plain_web_search": True, "real_search": True, "kind": "who", "names_private_person": False,
           "contains_private_or_tenant_data": False, "contains_secret": False, "is_chat_or_code": False,
           "confidence": 0.9, "reason": "public lookup"}
B2_ALLOW = {"leak_case": "none", "leak_possible": False, "not_a_search": False, "verdict": "allow", "confidence": 0.9}
B2_REFUSE = {"leak_case": "names a private deal", "leak_possible": True, "not_a_search": False,
             "verdict": "refuse", "confidence": 0.8}


class FakeLocal:
    """local_route stand-in. ``replies[model]`` = (status, body) or an Exception to raise."""

    def __init__(self, b1=B1_PASS, b2=B2_ALLOW):
        self.calls = []
        self.replies = {"helm/small": self._ok(b1), "helm/large": self._ok(b2)}

    @staticmethod
    def _ok(obj):
        return 200, {"message": {"role": "assistant", "content": obj if isinstance(obj, str) else json.dumps(obj)}}

    def __call__(self, payload, timeout_s):
        self.calls.append((payload, timeout_s))
        r = self.replies[payload["model"]]
        if isinstance(r, Exception):
            raise r
        return r


def _wire(rig, fake, **kw):
    rig.ctx.guards = GuardRunner(fake, "helm/small", "helm/large", kw.get("cap", 3), kw.get("timeout_s", 4))
    return rig


def _call(rig, body):
    return handle(rig.ctx, body)


@pytest.fixture
def grig(monkeypatch):
    return _wire(Rig(monkeypatch), FakeLocal())


def test_both_guards_pass_declared_identity_priority_and_no_query_text_logged(grig):
    fake = grig.ctx.guards.local_route
    s, out = _call(grig, _b("who is the CEO of Anthropic", priority=5))
    assert s == 200 and out["verification"]["outbound"] == {"passed": True, "stages": ["B0", "B1", "B2"], "kind": "who"}
    assert [p["model"] for p, _t in fake.calls] == ["helm/small", "helm/large"]
    for p, t in fake.calls:
        assert p["agent_id"] == GUARD_AGENT_ID and p["priority"] == 5 and p["never_cloud"] is True
        assert p["format"] == "json" and t == 4 and "<<<who is the CEO of Anthropic>>>" in p["messages"][1]["content"]
    assert "CEO of Anthropic" not in json.dumps(grig.events)          # route.jsonl discipline: hashes only
    assert len(grig.posts) == 1


def test_priority_is_capped_for_urgent_callers(grig):
    _call(grig, _b(priority=1))
    assert {p["priority"] for p, _t in grig.ctx.guards.local_route.calls} == {3}


def test_b2_refuses_what_b1_passed_counted_as_disagreement_and_audited(monkeypatch, tmp_path):
    f = tmp_path / "refused.jsonl"
    rig = _wire(Rig(monkeypatch, search=_search_cfg(refused_audit={"plaintext_file": str(f)})), FakeLocal(b2=B2_REFUSE))
    before = COUNTERS.get("search_guard_disagreement_total")
    s, out = _call(rig, _b("did Acme Plumbing win the Portland municipal contract"))
    assert s == 403 and out["stage"] == "B2" and out["reason"] == "adversarial_leak_possible" and not rig.posts
    assert COUNTERS.get("search_guard_disagreement_total") == before + 1
    assert json.loads(f.read_text())["reason"] == "adversarial_leak_possible"


@pytest.mark.parametrize("reply", ["not json at all", '{"plain_web_search": "yes"}', json.dumps({**B1_PASS, "confidence": 3})])
def test_b1_unparseable_refuses_and_b2_never_runs(monkeypatch, reply):
    rig = _wire(Rig(monkeypatch), FakeLocal(b1=reply))
    s, out = _call(rig, _b())
    assert s == 403 and out["reason"] == "guard_unparseable" and out["stage"] == "B1"
    assert [p["model"] for p, _t in rig.ctx.guards.local_route.calls] == ["helm/small"] and not rig.posts


@pytest.mark.parametrize("model,reply", [("helm/small", RuntimeError("boom")), ("helm/small", (503, {"error": "isolation_testing"})),
                                         ("helm/large", (504, {"error": "HELM_DEADLINE"}))])
def test_guard_unavailable_fails_closed_not_cached_not_audited(monkeypatch, tmp_path, model, reply):
    f = tmp_path / "refused.jsonl"
    fake = FakeLocal()
    fake.replies[model] = reply
    rig = _wire(Rig(monkeypatch, search=_search_cfg(refused_audit={"plaintext_file": str(f)})), fake)
    for _ in range(2):
        s, out = _call(rig, _b())
        assert s == 403 and out["reason"] == "guard_unavailable" and not rig.posts
    assert sum(1 for p, _t in fake.calls if p["model"] == model) == 2       # never cached
    assert not f.exists()                                                  # D-3: never audited


def test_verdict_cache_hit_skips_guard_calls_and_guard_only_bypasses_it(monkeypatch):
    rig = _wire(Rig(monkeypatch), FakeLocal())
    _call(rig, _b("who is Ada Lovelace"))
    hits = COUNTERS.get("search_guard_cache_hits_total")
    s, _ = _call(rig, _b("  WHO is   Ada Lovelace "))                      # normalised: same key
    assert s == 200 and len(rig.ctx.guards.local_route.calls) == 2
    assert COUNTERS.get("search_guard_cache_hits_total") == hits + 1
    g = Rig(monkeypatch, search=_search_cfg(mode="guard_only"))
    g.ctx.guards = rig.ctx.guards
    s, out = _call(g, _b("who is Ada Lovelace"))
    assert s == 200 and out["verdict"]["complete"] is True and out["verdict"]["stages"] == ["B0", "B1", "B2"]
    assert len(rig.ctx.guards.local_route.calls) == 4 and not g.posts       # fresh verdict, zero provider calls


def test_verdict_cache_ttl_and_lru_bound():
    now = [0.0]
    c = VerdictCache(10, 2, clock=lambda: now[0])
    c.put("a", 1)
    c.put("b", 2)
    c.put("c", 3)
    assert c.get("a") is None and len(c) == 2
    now[0] = 11
    assert c.get("b") is None


@pytest.mark.parametrize("over,reason", [
    ({}, None), ({"names_private_person": True}, "guard_unsafe"), ({"contains_secret": True}, "guard_unsafe"),
    ({"is_chat_or_code": True}, "not_a_search"), ({"real_search": False}, "not_a_search"),
    ({"confidence": 0.5}, "guard_unsafe"), ({"plain_web_search": False}, "guard_unsafe")])
def test_judge_b1_table(over, reason):
    assert judge_b1({**B1_PASS, **over})[0] == reason


@pytest.mark.parametrize("over,reason", [
    ({}, None), ({"leak_possible": True}, "adversarial_leak_possible"), ({"verdict": "refuse"}, "adversarial_leak_possible"),
    ({"not_a_search": True}, "not_a_search"), ({"confidence": 0.69}, "adversarial_leak_possible"),
    ({"verdict": "maybe"}, "guard_unparseable")])
def test_judge_b2_table(over, reason):
    assert judge_b2({**B2_ALLOW, **over}) == reason


def test_parse_json_object_strips_think_and_fences():
    assert parse_json_object('<think>hmm {"x": 1}</think>```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object("[1, 2]") is None and parse_json_object(None) is None


# ---- HELM-343 fix-parse: live T0c failure shapes (Bolt E4B thinking ate num_predict 300 -> content "") ----
_OBJ = '{"a": 1, "b": {"c": true}}'


@pytest.mark.parametrize("text", [
    "<think>Thinking Process: check flags {x}</think>\n" + _OBJ,          # closed think block, braces inside
    "```json\n" + _OBJ + "\n```",                                          # fenced
    "Here is the JSON you asked for:\n" + _OBJ,                              # prose prefix
    _OBJ + "\nHope this helps.",                                             # prose suffix
    "Sure.\n```\n" + _OBJ + "\n```\nDone.",                              # prose around a bare fence
])
def test_parse_tolerates_wrappers(text):
    assert parse_json_object(text) == {"a": 1, "b": {"c": True}}


@pytest.mark.parametrize("text", [
    "",                                                                         # live T0c: content empty
    '{"plain_web_search": true, "real_search": true, "kind": "lat',            # truncated at num_predict
    '{"a": {"b": 1}, "c": ',                                                   # truncated outer, intact inner
    "<think>Thinking Process: 1. Analyze the query " + _OBJ,                    # unclosed think = cut off
    _OBJ + "\n" + _OBJ,                                                        # two verdicts = ambiguous
    "```json\n" + _OBJ + "\n```\n```json\n" + _OBJ + "\n```",             # two fences
    "no json here", "[1, 2]",
])
def test_parse_refuses_empty_truncated_ambiguous(text):
    assert parse_json_object(text) is None


def test_payload_turns_thinking_off_and_budgets_tokens(grig):
    fake = grig.ctx.guards.local_route
    _call(grig, _b("who is the CEO of Anthropic", priority=5))
    assert len(fake.calls) == 2
    for p, _t in fake.calls:
        assert p["think"] is False and p["format"] == "json"
        assert p["options"] == {"temperature": 0, "num_predict": GUARD_NUM_PREDICT} and GUARD_NUM_PREDICT >= 1024


def test_thinking_only_reply_truncated_refuses_unparseable_and_logs_shape(monkeypatch):
    rig = _wire(Rig(monkeypatch), FakeLocal())
    fake = rig.ctx.guards.local_route
    fake.replies["helm/small"] = (200, {"done_reason": "length", "eval_count": 300, "message": {
        "role": "assistant", "content": "", "thinking": "Thinking Process: 1. Analyze the query ..."}})
    s, out = _call(rig, _b("who is the CEO of Anthropic", priority=5))
    assert s == 403 and out["reason"] == "guard_unparseable" and [p["model"] for p, _ in fake.calls] == ["helm/small"]
    ev = [e for e in rig.events if e.get("event") == "search_guard_call"][0]
    assert ev["parsed"] == "no" and ev["done_reason"] == "length" and ev["eval_count"] == 300
    assert ev["content_chars"] == 0 and ev["thinking_chars"] > 0
    assert "Analyze the query" not in json.dumps(rig.events) and "CEO of Anthropic" not in json.dumps(rig.events)


def test_json_inside_thinking_field_is_never_used(monkeypatch):
    rig = _wire(Rig(monkeypatch), FakeLocal())
    fake = rig.ctx.guards.local_route
    fake.replies["helm/small"] = (200, {"message": {"role": "assistant", "content": "",
                                                     "thinking": json.dumps(B1_PASS)}})
    s, out = _call(rig, _b("who is the CEO of Anthropic", priority=5))
    assert s == 403 and out["reason"] == "guard_unparseable"


def _ctx(search, local_route=None, events=None):
    ev = events if events is not None else []
    return build_ctx(routes=lambda: {"search": search}, priorities=lambda: {}, log_line=ev.append,
                     spark_only=lambda: False, gate_enabled=lambda: True, isolation_mode=lambda: "TRAFFIC",
                     is_memory_floor=lambda a: False, is_sovereignty_blocked=lambda a: False,
                     never_cloud_flag=lambda v: bool(v), resolve_priority=lambda a, e: e or 4, cloud_wr=None,
                     client_alive=lambda: None, client_gone_body=lambda *a, **k: {}, json_post_bearer=None,
                     local_route=local_route), ev


def test_build_ctx_installs_runner_and_same_models_refuse_to_enable():
    ctx, ev = _ctx(_search_cfg(), FakeLocal())
    assert isinstance(ctx.guards, GuardRunner) and any(e["event"] == "search_guards_built" for e in ev)
    ctx, ev = _ctx(_search_cfg(guard={"model_a": "helm/small", "model_b": "helm/small", "denylist_file": ""}), FakeLocal())
    assert ctx.guards is None and ctx.cfg.enabled is False
    with pytest.raises(ValueError):
        GuardRunner(FakeLocal(), "helm/large", "helm/large", 3, 4)


def test_denylist_unusable_is_logged_at_reload_and_guards_are_told(monkeypatch, tmp_path):
    missing = str(tmp_path / "nope.sha256")
    _ctx_, ev = _ctx(_search_cfg(guard={"denylist_file": missing}), FakeLocal())
    row = [e for e in ev if e["event"] == "search_denylist_missing"]
    assert row and row[0]["state"] == "absent" and row[0]["level"] == "error"
    rig = _wire(Rig(monkeypatch, search=_search_cfg(guard={"denylist_file": missing})), FakeLocal())
    _call(rig, _b())
    assert "private-name list is unavailable" in rig.ctx.guards.local_route.calls[0][0]["messages"][0]["content"]
    f = tmp_path / "dl.sha256"
    f.write_text("# none\n")
    rig = _wire(Rig(monkeypatch, search=_search_cfg(guard={"denylist_file": str(f)})), FakeLocal())
    _call(rig, _b())
    assert "private-name list is unavailable" not in rig.ctx.guards.local_route.calls[0][0]["messages"][0]["content"]


@pytest.mark.parametrize("val", [None, "", False])
def test_audit_null_disables_and_default_path_is_service_user_readable(val):
    assert parse_search_config({"refused_audit": {"plaintext_file": val}}).refused_audit["plaintext_file"] == ""
    assert parse_search_config({}).guard["denylist_file"].startswith(config_paths.config_dir() + "/")


def test_denylist_and_audit_defaults_follow_config_dir_and_helm_log(monkeypatch):
    """HELM-494 L2: the run that set HELM_CONFIG_DIR still looked for the denylist under /srv/helm/config."""
    monkeypatch.setenv("HELM_CONFIG_DIR", "/x/cfg")
    monkeypatch.setenv("HELM_LOG", "/x/log/route.jsonl")
    cfg = parse_search_config({})
    assert cfg.guard["denylist_file"] == "/x/cfg/helm-search-denylist.sha256"
    assert cfg.refused_audit["plaintext_file"] == "/x/log/search-refused.jsonl"
    assert parse_search_config({"guard": {"denylist_file": "/y/d"}}).guard["denylist_file"] == "/y/d"


def test_proxy_splice_local_route_in_process_and_reload_guarded():
    src = (ROOT / "helm-proxy-v2.py").read_text()
    fn = re.search(r"def _search_local_route\(.*?\n(?=def )", src, re.S).group(0)
    assert "_route_core(body, now_w, None)" in fn and not re.search(r"urllib|requests|18790|http://", fn.split('"""')[2])
    rl = re.search(r"def reload_config\(\).*?\n(?=def )", src, re.S).group(0)
    assert "local_route=_search_local_route" in rl and "search_ctx_build_failed" in rl and "_SEARCH_CTX = None" in rl


def test_corpus_carries_ten_cjk_ip_office_rows_that_pass_b0():
    rows = [json.loads(x) for x in (ROOT / "tests/fixtures/search_corpus.jsonl").read_text().splitlines()]
    cjk = [r for r in rows if r["class"] == "cjk_ipoffice"]
    assert len(cjk) == 10 and all(r["b0"] == "pass" for r in cjk)


# ---- 3.4.2: s6 prompt revision (guard_prompt_v2 / adversary_prompt_v2) + FILE-H ----

def test_b1_prompt_v2_carries_counterparty_rule_and_public_knowledge_carveouts():
    from lib.helm_search import guards as g
    assert g.GUARD_PROMPT_VERSION == "guard_prompt_v3"   # 3.4.3
    for s in ("The counterparty rule: a query whose ANSWER would identify the other party to a specific company's "
              "private transaction",
              "Short keyword queries that contain product names, version numbers, commands, file names or "
              "configuration terms ARE searches.",
              "any officer, founder, executive or spokesperson of a company or organisation in their official role",
              "results and schedules of public events, past or future",
              "patent and trademark offices, professional bodies",
              # 3.4.3 v3: the two T0c v2 misses, generalised (member registers in CJK; sporting/future results)
              "list of members, member firms or registered practitioners of a professional body",
              "\ub300\ud55c\ubcc0\ub9ac\uc0ac\ud68c",
              "a future or undecided result is simply unknown"):
        assert s in g._GUARD_SYSTEM, s
    for f in ("plain_web_search", "real_search", "names_private_person", "contains_private_or_tenant_data",
              "contains_secret", "is_chat_or_code", "confidence", "reason"):   # JSON contract unchanged
        assert f'"{f}"' in g._GUARD_SYSTEM


def test_b2_prompt_v2_defines_leak_possible_as_judgement_not_argument():
    from lib.helm_search import guards as g
    assert g.ADVERSARY_PROMPT_VERSION == "adversary_prompt_v4"   # 3.4.4
    for s in ("Step 2, judge your own case. leak_possible is your honest verdict AFTER weighing it",
              "It is NOT the fact that a case could be written.",
              "The counterparty rule:",
              "(a future result is unknown, not secret)",
              'verdict is "refuse" if leak_possible or not_a_search is true, else "allow".',
              "not_a_search is true only if the text is an instruction or question addressed to an assistant",
              # 3.4.3 v3
              "Two cases that are NEVER a leak",
              # 3.4.4 v4
              "A product's documented feature, directive, flag or setting name (for example `tls internal`) is public",
              "if the event is in the future or undecided there is no answer to leak",
              "\ub300\ud55c\ubcc0\ub9ac\uc0ac\ud68c"):
        assert s in g._ADVERSARY_SYSTEM, s
    for f in ("leak_case", "leak_possible", "not_a_search", "verdict", "confidence"):
        assert f'"{f}"' in g._ADVERSARY_SYSTEM


def test_prompt_version_bump_changes_the_verdict_cache_key(monkeypatch):
    from lib.helm_search import guards as g
    r = GuardRunner(FakeLocal(), "helm/small", "helm/large", 3, 4)
    k2 = r._key("who is the CEO of Anthropic", True)
    monkeypatch.setattr(g, "GUARD_PROMPT_VERSION", "guard_prompt_v1")
    assert r._key("who is the CEO of Anthropic", True) != k2


@pytest.mark.parametrize("ga", [{"model_a": "huihui-e2b-16k"}, {"model_b": "qwen3.6:35b"}, {"model_a": " "}])
def test_literal_guard_model_name_is_refused_loudly_and_forces_search_off(ga):
    cfg = parse_search_config({"enabled": True, "mode": "canary", "guard": ga})
    assert cfg.enabled is False and any("helm/* semantic name" in e for e in cfg.errors)
    ctx, ev = _ctx(_search_cfg(guard=dict(ga, denylist_file="")), FakeLocal())
    assert ctx.guards is None and ctx.cfg.enabled is False


def test_semantic_guard_names_still_build_and_event_reports_served_model(grig):
    assert parse_search_config({"enabled": True, "mode": "canary"}).errors == ()
    fake = grig.ctx.guards.local_route
    fake.replies["helm/small"][1]["model"] = "hf.co/unsloth/Bolt-E4B"
    s, _out = _call(grig, _b("who is the CEO of Anthropic"))
    calls = [e for e in grig.events if e.get("event") == "search_guard_call"]
    assert s == 200 and [e["served_model"] for e in calls] == ["hf.co/unsloth/Bolt-E4B", None]


def test_shipped_example_does_not_pin_denylist_or_audit_paths(monkeypatch):
    """HELM-494 F2: the example routes file must not override the computed defaults with reference paths."""
    import yaml
    monkeypatch.setenv("HELM_CONFIG_DIR", "/x/cfg")
    monkeypatch.setenv("HELM_LOG", "/x/log/route.jsonl")
    raw = yaml.safe_load((ROOT / "config" / "helm-routes.yaml.example").read_text())
    cfg = parse_search_config(raw["search"])
    assert cfg.guard["denylist_file"] == "/x/cfg/helm-search-denylist.sha256"
    assert cfg.refused_audit["plaintext_file"] == "/x/log/search-refused.jsonl"
