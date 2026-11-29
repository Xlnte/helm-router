"""HELM-240 tests (v2.20): caller sampling knobs reach Ollama as the options it reads.

Same safety pattern as the other suites: the proxy is never imported; the helpers are
AST-extracted and exec'd in an isolated namespace. Source-level checks pin the wiring
(dispatch calls the helper, the log-only key never goes on a wire, events log it).
Run:  python3 -m pytest /srv/helm/tests/test_helm240_sampling_options.py -q
"""
import ast
import os
from pathlib import Path

import pytest

_SRC = Path(os.environ.get("HELM_THERMAL_SRC") or
            Path(__file__).resolve().parent.parent / "helm-proxy-v2.py")
_FUNCS = {"_apply_ollama_sampling", "_options_applied_fields", "_apply_openai_sampling",
          "_sampling_knob_value", "_apply_tier_options"}      # R2 S-6
_CONSTS = {"_OLLAMA_THINK_LEVELS", "_OLLAMA_EXTRA_KNOBS", "_OPENAI_EXTRA_KNOBS", "_TIER_OPTION_ALIASES"}


@pytest.fixture(scope="module")
def ns():
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in _FUNCS)
            or (isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id in _CONSTS for t in n.targets))]
    assert {n.name for n in keep if isinstance(n, ast.FunctionDef)} == _FUNCS
    space = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), space)
    return space


def _run(ns, payload):
    ns["_apply_ollama_sampling"](payload)
    return payload


def test_top_level_temperature_and_max_tokens_map_to_options(ns):
    p = _run(ns, {"messages": [], "temperature": 0.0, "max_tokens": 2500})
    assert p["options"] == {"temperature": 0.0, "num_predict": 2500}
    assert p["_options_applied"] == {"temperature": 0.0, "num_predict": 2500,
                                     "mapped": ["temperature", "num_predict"]}


def test_zero_temperature_is_applied_not_dropped(ns):
    p = _run(ns, {"temperature": 0})
    assert p["options"]["temperature"] == 0


def test_max_completion_tokens_maps_when_max_tokens_absent(ns):
    p = _run(ns, {"max_completion_tokens": 300})
    assert p["options"]["num_predict"] == 300


def test_explicit_options_win_over_top_level(ns):
    p = _run(ns, {"temperature": 0.9, "max_tokens": 10,
                  "options": {"temperature": 0.1, "num_predict": 99}})
    assert p["options"] == {"temperature": 0.1, "num_predict": 99}
    assert p["_options_applied"]["temperature"] == 0.1
    assert p["_options_applied"]["num_predict"] == 99
    assert p["_options_applied"]["mapped"] == []


def test_other_options_preserved(ns):
    p = _run(ns, {"temperature": 0.2, "options": {"num_ctx": 8192, "top_p": 0.5}})
    assert p["options"] == {"num_ctx": 8192, "top_p": 0.5, "temperature": 0.2}


def test_caller_options_dict_not_aliased(ns):
    caller = {"num_ctx": 4096}
    p = _run(ns, {"temperature": 0.3, "options": caller})
    assert caller == {"num_ctx": 4096}
    assert p["options"] is not caller


def test_no_knobs_is_byte_identical(ns):
    p = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
    before = dict(p)
    assert _run(ns, p) == before
    p2 = {"messages": [], "options": {"num_ctx": 1024}}
    before2 = {"messages": [], "options": {"num_ctx": 1024}}
    assert _run(ns, p2) == before2
    assert "_options_applied" not in p2


@pytest.mark.parametrize("bad", [True, False, "0.5", None, [1]])
def test_non_numeric_temperature_ignored(ns, bad):
    p = _run(ns, {"temperature": bad})
    assert "options" not in p and "_options_applied" not in p


@pytest.mark.parametrize("bad", [0, -5, True, "100", 12.5, None])
def test_bad_max_tokens_ignored(ns, bad):
    p = _run(ns, {"max_tokens": bad})
    assert "options" not in p and "_options_applied" not in p


@pytest.mark.parametrize("val", [False, True, "low", "medium", "high"])
def test_top_level_think_passes_through_and_is_logged(ns, val):
    p = _run(ns, {"think": val})
    assert p["think"] == val
    assert p["_options_applied"] == {"think": val, "mapped": []}


def test_invalid_think_not_logged_as_applied(ns):
    p = _run(ns, {"think": "banana"})
    assert "_options_applied" not in p


def test_options_think_lifted_to_top_level(ns):
    p = _run(ns, {"options": {"think": False, "num_ctx": 2048}})
    assert p["think"] is False
    assert p["options"] == {"num_ctx": 2048}
    assert p["_options_applied"]["mapped"] == ["think"]


def test_top_level_think_wins_over_options_think(ns):
    p = _run(ns, {"think": True, "options": {"think": False}})
    assert p["think"] is True
    assert "think" not in p["options"]


def test_second_pass_for_fallback_tier_is_idempotent_and_keeps_mapped(ns):
    p = {"temperature": 0.0, "max_tokens": 50}
    _run(ns, p)
    snap = (dict(p["options"]), list(p["_options_applied"]["mapped"]))
    _run(ns, p)
    assert (p["options"], p["_options_applied"]["mapped"]) == snap


def test_non_dict_payload_is_noop(ns):
    ns["_apply_ollama_sampling"](None)
    ns["_apply_ollama_sampling"]([1])


def test_log_fields_helper(ns):
    f = ns["_options_applied_fields"]
    assert f({}) == {}
    assert f(None) == {}
    assert f({"_options_applied": {"temperature": 0.0, "mapped": []}}) == {
        "options_applied": {"temperature": 0.0, "mapped": []}}


# ---- wiring pins (source level) -------------------------------------------------
def _src():
    return _SRC.read_text(encoding="utf-8")


def test_log_only_key_is_stripped_before_every_wire():
    tree = ast.parse(_src())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_WR_PAYLOAD_KEYS" for t in node.targets):
            assert "_options_applied" in ast.literal_eval(node.value)
            return
    pytest.fail("_WR_PAYLOAD_KEYS not found")


def test_dispatch_applies_sampling_inside_ollama_branch():
    tree = ast.parse(_src())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    text = ast.get_source_segment(_src(), fn)
    ollama_at = text.index('if provider == "ollama":')
    call_at = text.index("_apply_ollama_sampling")
    assert call_at > ollama_at, "sampling map must run only on the ollama provider path"
    # ... and after the num_ctx injection so the merged options dict is what gets mapped
    assert call_at > text.index("num_ctx_inject")


def test_chat_events_log_options_applied():
    assert _src().count("_options_applied_fields(") >= 4  # def + route + legacy + generate


# ---- review (v2.21): mirror map for OpenAI-shaped providers -------------------

def _run_oai(ns, payload):
    ns["_apply_openai_sampling"](payload)
    return payload


def test_openai_mirror_maps_ollama_options_to_top_level(ns):
    p = _run_oai(ns, {"messages": [], "options": {"temperature": 0, "num_predict": 12}})
    assert p["temperature"] == 0 and p["max_tokens"] == 12
    assert p["_options_applied"] == {"temperature": 0, "max_tokens": 12,
                                     "mapped": ["temperature", "max_tokens"]}
    assert p["options"] == {"temperature": 0, "num_predict": 12}  # left for ollama fallback


def test_openai_mirror_top_level_wins_over_options(ns):
    p = _run_oai(ns, {"temperature": 0.7, "max_tokens": 50,
                      "options": {"temperature": 0.1, "num_predict": 99}})
    assert p["temperature"] == 0.7 and p["max_tokens"] == 50
    assert p["_options_applied"]["mapped"] == []


def test_openai_mirror_max_completion_tokens_blocks_num_predict(ns):
    p = _run_oai(ns, {"max_completion_tokens": 300, "options": {"num_predict": 99}})
    assert "max_tokens" not in p
    assert p["_options_applied"]["max_tokens"] == 300


def test_openai_mirror_no_options_is_byte_identical(ns):
    p = {"messages": [], "temperature": 0.2}
    before = dict(p)
    assert _run_oai(ns, p) == before
    p2 = {"messages": [], "options": {"num_ctx": 2048}}
    before2 = {"messages": [], "options": {"num_ctx": 2048}}
    assert _run_oai(ns, p2) == before2


@pytest.mark.parametrize("bad", [True, "0.5", None, [1]])
def test_openai_mirror_ignores_bad_option_values(ns, bad):
    p = _run_oai(ns, {"options": {"temperature": bad, "num_predict": bad}})
    assert "temperature" not in p and "max_tokens" not in p and "_options_applied" not in p


def test_openai_mirror_second_pass_idempotent(ns):
    p = {"options": {"temperature": 0.3, "num_predict": 20}}
    _run_oai(ns, p)
    snap = (p["temperature"], p["max_tokens"], list(p["_options_applied"]["mapped"]))
    _run_oai(ns, p)
    assert (p["temperature"], p["max_tokens"], p["_options_applied"]["mapped"]) == snap


def test_both_helpers_round_trip_on_fallback_chain(ns):
    # cloud tier first (openai mirror), then ollama fallback: neither pass clobbers the other.
    p = {"options": {"temperature": 0.0, "num_predict": 40}}
    _run_oai(ns, p)
    ns["_apply_ollama_sampling"](p)
    assert p["options"] == {"temperature": 0.0, "num_predict": 40}
    assert p["temperature"] == 0.0 and p["max_tokens"] == 40
    assert p["_options_applied"]["mapped"] == ["temperature", "max_tokens"]


def test_dispatch_applies_openai_mirror_before_cloud_branches():
    tree = ast.parse(_src())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    text = ast.get_source_segment(_src(), fn)
    call_at = text.index("_apply_openai_sampling")
    assert call_at < text.index('if provider == "minimax":')
    assert call_at < text.index('if provider == "openrouter":')
    assert 'if provider in ("openrouter", "minimax"):' in text


def test_legacy_generate_carries_options_think_format():
    tree = ast.parse(_src())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Handler")
    fn = next(n for n in cls.body
              if isinstance(n, ast.FunctionDef) and n.name == "_handle_legacy_generate")
    text = ast.get_source_segment(_src(), fn)
    assert 'routed_payload["options"] = dict(options)' in text
    assert 'for _k in ("think", "format"):' in text


# ================================================================== R2 S-6 (HELM-240/245/246, review F-10)
@pytest.fixture
def ns6(ns):
    return ns


@pytest.mark.parametrize("knob,val", [("top_p", 0.9), ("top_k", 40), ("min_p", 0.05), ("stop", ["###"]),
                                      ("seed", 7), ("repeat_penalty", 1.1), ("frequency_penalty", 0.2),
                                      ("presence_penalty", 0.3)])
def test_ollama_knob_mapping(ns6, knob, val):
    p = {"messages": [], knob: val}
    ns6["_apply_ollama_sampling"](p)
    assert p["options"][knob] == val and knob in p["_options_applied"]["mapped"]
    q = {knob: val, "options": {knob: val if knob == "stop" else 99}}      # explicit options.* wins
    ns6["_apply_ollama_sampling"](q)
    assert q["options"][knob] == (val if knob == "stop" else 99)
    s = {"stop": "###"}
    ns6["_apply_ollama_sampling"](s)
    assert s["options"]["stop"] == ["###"]                                 # string -> list


@pytest.mark.parametrize("knob,val", [("top_p", 0.9), ("stop", ["x"]), ("seed", 3),
                                      ("frequency_penalty", 0.1), ("presence_penalty", 0.1)])
def test_openai_knob_mapping(ns6, knob, val):
    p = {"options": {knob: val}}
    ns6["_apply_openai_sampling"](p)
    assert p[knob] == val and knob in p["_options_applied"]["mapped"]
    q = {knob: val, "options": {knob: "ignored-because-top-level-wins"}}
    ns6["_apply_openai_sampling"](q)
    assert q[knob] == val


def test_tier_defaults_never_override_caller(ns6):
    tier = {"options": {"temperature": 0.2, "num_predict": 512, "think": False}}
    mine = {"temperature": 0.9, "max_tokens": 50}                          # caller sent temp + token alias
    ns6["_apply_tier_options"](tier, mine)
    ns6["_apply_ollama_sampling"](mine)
    assert mine["options"]["temperature"] == 0.9 and mine["options"]["num_predict"] == 50
    assert mine["_options_applied"]["tier_defaults"] == ["think"] and mine["think"] is False
    empty = {"messages": []}
    ns6["_apply_tier_options"](tier, empty)
    ns6["_apply_ollama_sampling"](empty)
    assert empty["options"] == {"temperature": 0.2, "num_predict": 512} and empty["think"] is False
    assert sorted(empty["_options_applied"]["tier_defaults"]) == ["num_predict", "temperature", "think"]
    nxt = {"messages": [], "options": dict(empty["options"]), "think": False, "_options_applied": empty["_options_applied"]}
    ns6["_apply_tier_options"]({"options": {"temperature": 0.7}}, nxt)       # fallback tier: previous defaults stripped
    assert nxt["options"] == {"temperature": 0.7} and "think" not in nxt


def test_think_string_coerced_on_bool_tier(ns6):
    p = {"think": "high"}
    ns6["_apply_tier_options"]({}, p)
    ns6["_apply_ollama_sampling"](p)
    assert p["think"] is True and p["_options_applied"]["think_coerced"] is True
    q = {"think": "high"}
    ns6["_apply_tier_options"]({"think_levels": "string"}, q)
    assert q["think"] == "high"


def test_bad_keep_alive_refused_and_logged():
    src = _SRC.read_text(encoding="utf-8")
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "_channels_keep_alive")
    events = []
    space = {"log_line": events.append, "_routes": {}}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(_SRC), "exec"), space)
    for ok in ("30m", "90s", "-1", "1.5h", 300, "500ms"):
        space["_routes"] = {"channels": {"models": {"m": {"keep_alive": ok}}}}
        assert space["_channels_keep_alive"]("m") == ok
    for bad in ("soon", "m", "30x", "1e3", "--1", ".5m"):
        space["_routes"] = {"channels": {"models": {"m": {"keep_alive": bad}}}}
        assert space["_channels_keep_alive"]("m") is None
    assert len([e for e in events if e["event"] == "channels_config_invalid"]) == 6
