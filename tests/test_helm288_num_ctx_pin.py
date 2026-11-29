"""HELM-288 (a) (R2 S-7): a pinned tier overrides a caller's differing options.num_ctx."""
import ast
import os
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"


def _pin(conf=None):
    node = next(n for n in ast.parse(_SRC.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == "_num_ctx_pin")
    ns = {"os": os, "_conf": conf or {}}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102 - harness precedent
    return ns["_num_ctx_pin"]


def test_base_url_tier_pins_caller_num_ctx(monkeypatch):
    monkeypatch.delenv("HELM_NUM_CTX_PIN", raising=False)
    pin = _pin()
    assert pin({"base_url": "http://127.0.0.1:11535", "context_window": 16384}) is True
    assert pin({"base_url": "http://127.0.0.1:11535", "num_ctx_pin": False}) is False   # per-tier wins
    # dispatch() overrides + logs only when pinned and the values differ
    src = _SRC.read_text()
    d = ast.get_source_segment(src, next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "dispatch"))
    assert 'log_line({"event": "num_ctx_clamped"' in d and '_pin(tier_spec) and _opts["num_ctx"] != int(_cw)' in d
    assert d.index("num_ctx_inject") < d.index("num_ctx_clamped")


def test_main_tier_not_pinned_by_default(monkeypatch):
    monkeypatch.delenv("HELM_NUM_CTX_PIN", raising=False)
    assert _pin()({"context_window": 65536}) is False
    assert _pin({"HELM_NUM_CTX_PIN": "true"})({"context_window": 65536}) is True         # flag turns it on
    assert _pin({"HELM_NUM_CTX_PIN": "true"})({"context_window": 65536, "num_ctx_pin": False}) is False
