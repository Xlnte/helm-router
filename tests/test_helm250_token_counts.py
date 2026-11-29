"""HELM-250 (v2.23): route.jsonl usage comes from Ollama's own counts, not a dead estimator.

Defect: `_extract_usage`'s ollama branch ignored `eval_count` / `prompt_eval_count` and estimated
with tiktoken; tiktoken is not installed for the unit's interpreter (/usr/bin/python3), so `_enc`
was None and every Ollama route event logged tokens_prompt 0 / tokens_completion 0 /
tokens_estimated True (346/346 on 2026-10-15). The same silent 0 from `_count_tokens` disabled
the `ctx_upgrade` branch in dispatch(). Root cause: see "Fix under test" below.

Fix under test:
  * Ollama reply WITH counts  -> real counts, estimated=False (a present-but-0 key is real).
  * Ollama reply WITHOUT counts, tiktoken present -> tiktoken estimate, estimated=True.
  * tiktoken missing (_enc None) -> chars4 estimate (never 0 for non-empty text), ONE
    `token_estimator_fallback` log event per process, every use counted.
  * OpenAI-shaped reply (openai/openrouter/minimax, and an Ollama reply already translated to
    OpenAI shape) -> usage.*, estimated=False.
  * `_ollama_reply_fields`: done_reason + thinking_chars for the route event.
  * `_count_tokens` with tiktoken missing is non-zero, so ctx_upgrade can fire again.
  * Source pins: the route / legacy_route / legacy_generate events carry the new fields.

Harness: AST-extract the helpers and exec them with stubs (precedent: test_helm248_tier_timeout.py).
Nothing here reaches HELM, Ollama or a database.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SRC = _REPO / "helm-proxy-v2.py"

_WANTED_FUNCS = {
    "_token_estimator_name", "_note_token_estimator_fallback", "_estimate_text_tokens",
    "_count_tokens", "_ollama_reply_fields", "_extract_usage",
}
_WANTED_CONSTS = {"_TOKEN_ESTIMATE", "_CHARS_PER_TOKEN_FALLBACK", "CTX_THRESHOLD"}


class _FakeEnc:
    """Stand-in tiktoken encoder: one token per whitespace-separated word."""

    def encode(self, text):
        return text.split()


def _ver(text: str) -> tuple:
    """HELM-343 3.4.3: VERSION is dotted (3.4.3); float() broke on the third component from 3.4.1 on."""
    return tuple(int(x) for x in text.strip().split("."))

def _load_namespace(enc):
    src = _SRC.read_text()
    tree = ast.parse(src)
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
    assert not missing, f"helpers missing from helm-proxy-v2.py: {missing}"
    events = []
    ns = {
        "__name__": "helm250_ns",
        "sys": __import__("sys"),
        "_enc": enc,
        "log_line": lambda ev: events.append(dict(ev)),
    }
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102
    ns["_events"] = events
    return ns


@pytest.fixture
def ns_tiktoken():
    return _load_namespace(_FakeEnc())


@pytest.fixture
def ns_no_tiktoken():
    return _load_namespace(None)


OLLAMA_WITH_COUNTS = {
    "model": "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:Q8_0",
    "message": {"role": "assistant", "content": "", "thinking": "x" * 31_000},
    "done": True, "done_reason": "length",
    "prompt_eval_count": 27_412, "eval_count": 8_192,
    "total_duration": 410_000_000_000,
}
OLLAMA_NO_COUNTS = {
    "model": "huihui-e2b-16k",
    "message": {"role": "assistant", "content": "four words of reply"},
    "done": True, "done_reason": "stop",
}
OPENAI_SHAPED = {
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 55, "completion_tokens": 7, "total_tokens": 62},
}
REQUEST = {"messages": [{"role": "system", "content": "be brief"},
                        {"role": "user", "content": "say one two three four"}]}


# --- 1. Ollama reply WITH counts ---------------------------------------------------------

@pytest.mark.parametrize("enc_fixture", ["ns_tiktoken", "ns_no_tiktoken"])
def test_ollama_counts_are_real_regardless_of_tiktoken(request, enc_fixture):
    ns = request.getfixturevalue(enc_fixture)
    u = ns["_extract_usage"](OLLAMA_WITH_COUNTS, "ollama", REQUEST)
    assert u == {"prompt": 27_412, "completion": 8_192, "estimated": False}
    assert ns["_TOKEN_ESTIMATE"]["fallback_total"] == 0, "real counts must never touch the estimator"
    assert ns["_events"] == []


def test_ollama_present_zero_count_is_real_not_estimated(ns_no_tiktoken):
    # A `load`-only reply carries eval_count 0: present key == real count (0), not an estimate.
    resp = {"model": "m", "done": True, "done_reason": "load", "eval_count": 0,
            "prompt_eval_count": 0, "message": {"role": "assistant", "content": ""}}
    u = ns_no_tiktoken["_extract_usage"](resp, "ollama", REQUEST)
    assert u == {"prompt": 0, "completion": 0, "estimated": False}


def test_ollama_generate_shape_counts(ns_no_tiktoken):
    resp = {"model": "m", "response": "text", "done": True, "done_reason": "stop",
            "prompt_eval_count": 12, "eval_count": 3}
    assert ns_no_tiktoken["_extract_usage"](resp, "ollama", REQUEST) == {
        "prompt": 12, "completion": 3, "estimated": False}


# --- 2. Ollama reply WITHOUT counts, tiktoken present -------------------------------------

def test_ollama_no_counts_tiktoken_estimates(ns_tiktoken):
    u = ns_tiktoken["_extract_usage"](OLLAMA_NO_COUNTS, "ollama", REQUEST)
    assert u["estimated"] is True
    assert u["completion"] == 4          # "four words of reply"
    assert u["prompt"] == 2 + 5          # "be brief" + "say one two three four"
    assert ns_tiktoken["_TOKEN_ESTIMATE"]["fallback_total"] == 0
    assert ns_tiktoken["_token_estimator_name"]() == "tiktoken"


def test_estimate_includes_thinking_text(ns_tiktoken):
    resp = {"model": "m", "done": True,
            "message": {"role": "assistant", "content": "", "thinking": "a b c d e f"}}
    u = ns_tiktoken["_extract_usage"](resp, "ollama", {})
    assert u == {"prompt": 0, "completion": 6, "estimated": True}


# --- 3. tiktoken MISSING: loud, counted, never a silent 0 ---------------------------------

def test_no_tiktoken_is_never_silent_zero(ns_no_tiktoken):
    ns = ns_no_tiktoken
    u = ns["_extract_usage"](OLLAMA_NO_COUNTS, "ollama", REQUEST)
    assert u["estimated"] is True
    assert u["completion"] == -(-len("four words of reply") // 4) == 5
    assert u["prompt"] == -(-len("be brief") // 4) + -(-len("say one two three four") // 4)
    assert u["prompt"] > 0 and u["completion"] > 0
    assert ns["_token_estimator_name"]() == "chars4"


def test_no_tiktoken_logs_once_and_counts_every_use(ns_no_tiktoken):
    ns = ns_no_tiktoken
    for _ in range(3):
        ns["_extract_usage"](OLLAMA_NO_COUNTS, "ollama", REQUEST)
    fb = [e for e in ns["_events"] if e["event"] == "token_estimator_fallback"]
    assert len(fb) == 1, "fallback is logged ONCE per process, not per call"
    assert fb[0]["method"] == "chars4" and "tiktoken" in fb[0]["reason"]
    # 3 calls x (2 prompt parts + 1 completion) = 9 estimator uses
    assert ns["_TOKEN_ESTIMATE"]["fallback_total"] == 9
    assert ns["_TOKEN_ESTIMATE"]["fallback_logged"] is True


def test_empty_text_is_zero_without_counting_a_fallback(ns_no_tiktoken):
    ns = ns_no_tiktoken
    assert ns["_estimate_text_tokens"]("", "t") == 0
    assert ns["_TOKEN_ESTIMATE"]["fallback_total"] == 0


def test_count_tokens_no_tiktoken_can_trip_ctx_upgrade(ns_no_tiktoken):
    """Before HELM-250 this returned 0 and `ctx_upgrade` could never fire."""
    ns = ns_no_tiktoken
    big = {"messages": [{"role": "user", "content": "x" * 40_000}]}
    n = ns["_count_tokens"](big)
    assert n == 10_000
    assert n > ns["CTX_THRESHOLD"]
    assert ns["_count_tokens"]({"messages": [{"role": "user", "content": "tiny"}]}) == 1


def test_count_tokens_handles_openai_content_parts(ns_tiktoken):
    payload = {"prompt": "p q", "system": "s",
               "messages": [{"role": "user", "content": [{"type": "text", "text": "one two"},
                                                          {"type": "image_url", "image_url": {}}]}]}
    assert ns_tiktoken["_count_tokens"](payload) == 2 + 1 + 2


def test_count_tokens_never_raises(ns_no_tiktoken):
    assert ns_no_tiktoken["_count_tokens"]({"messages": "not-a-list"}) == 0
    assert ns_no_tiktoken["_count_tokens"]({"messages": [None, 3]}) == 0


# --- 4. OpenAI-shaped replies ---------------------------------------------------------------

@pytest.mark.parametrize("provider", ["openai", "openrouter", "minimax"])
def test_openai_shape_uses_usage(ns_no_tiktoken, provider):
    assert ns_no_tiktoken["_extract_usage"](OPENAI_SHAPED, provider, REQUEST) == {
        "prompt": 55, "completion": 7, "estimated": False}


def test_ollama_reply_translated_to_openai_shape_keeps_real_counts(ns_no_tiktoken):
    translated = {**OPENAI_SHAPED, "_helm": {"translated_from": "ollama"}}
    assert ns_no_tiktoken["_extract_usage"](translated, "ollama", REQUEST) == {
        "prompt": 55, "completion": 7, "estimated": False}


def test_anthropic_shape_unchanged(ns_no_tiktoken):
    resp = {"usage": {"input_tokens": 9, "output_tokens": 4}}
    assert ns_no_tiktoken["_extract_usage"](resp, "anthropic") == {
        "prompt": 9, "completion": 4, "estimated": False}


def test_non_dict_reply_is_estimated_zero(ns_no_tiktoken):
    assert ns_no_tiktoken["_extract_usage"](None, "ollama") == {"prompt": 0, "completion": 0, "estimated": True}
    assert ns_no_tiktoken["_extract_usage"]("x", "ollama") == {"prompt": 0, "completion": 0, "estimated": True}


# --- 5. done_reason + thinking_chars for the route event -----------------------------------

def test_ollama_reply_fields_chat_shape(ns_no_tiktoken):
    assert ns_no_tiktoken["_ollama_reply_fields"](OLLAMA_WITH_COUNTS) == {
        "done_reason": "length", "thinking_chars": 31_000}
    assert ns_no_tiktoken["_ollama_reply_fields"](OLLAMA_NO_COUNTS) == {
        "done_reason": "stop", "thinking_chars": 0}


def test_ollama_reply_fields_generate_shape_top_level_thinking(ns_no_tiktoken):
    resp = {"model": "m", "response": "", "thinking": "abc", "done": True, "done_reason": "length"}
    assert ns_no_tiktoken["_ollama_reply_fields"](resp) == {"done_reason": "length", "thinking_chars": 3}


def test_ollama_reply_fields_absent_for_non_ollama(ns_no_tiktoken):
    assert ns_no_tiktoken["_ollama_reply_fields"](OPENAI_SHAPED) == {}
    assert ns_no_tiktoken["_ollama_reply_fields"]({"error": "ollama_unreachable"}) == {}
    assert ns_no_tiktoken["_ollama_reply_fields"](None) == {}


# --- 6. Source pins: the log events carry the fields ---------------------------------------

def _block(src: str, marker: str, span: int = 60) -> str:
    i = src.index(marker)
    return src[i:i + span * 120]


def test_route_event_carries_new_fields():
    src = _SRC.read_text()
    blk = _block(src, '"event": "route", "task_id": task_id')
    assert '"tokens_estimator"' in blk
    assert "**_ollama_reply_fields(resp)" in blk


def test_legacy_events_meter_from_raw_reply():
    src = _SRC.read_text()
    for marker in ('"event": "legacy_route", "path": legacy_path', '"event": "legacy_generate"'):
        blk = _block(src, marker)
        assert '"tokens_prompt": _usage["prompt"]' in blk, marker
        assert "**_reply_fields" in blk, marker
    # usage is taken BEFORE _translate_response drops eval_count
    i_usage = src.index('_usage = _extract_usage(_raw_resp, tier_spec.get("provider"), body)')
    i_xlat = src.index("resp = _translate_response(resp, from_shape=provider_shape")
    assert i_usage < i_xlat
    # /api/generate translation no longer hard-codes done_reason "stop"
    assert '"done_reason": _reply_fields.get("done_reason") or "stop"' in src
    assert re.search(r'"done_reason": "stop",\n\s+"_helm": \{"tier": tier_key', src) is None


def test_ctx_upgrade_names_its_estimator():
    src = _SRC.read_text()
    blk = _block(src, '"event": "ctx_upgrade"', span=6)
    assert '"estimator": _token_estimator_name()' in blk


def test_metrics_export_fallback_counter():
    src = _SRC.read_text()
    assert 'emit("token_estimator_fallback_total"' in src


def test_version_bumped():
    assert _ver((_REPO / "VERSION").read_text()) >= (2, 23)
