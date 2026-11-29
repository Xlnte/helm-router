"""HELM-329 L1 + L3: public-safe defaults in the proxy.

L1: _presi_chat_id() has no built-in chat id; empty => _tg_send_presi logs and skips.
L3: the embeddings handler reads OLLAMA_HOST/OLLAMA_PORT from helm.conf (_conf), like every
    other Ollama call site, not from the process environment.
(L2, restart_enabled default False, is asserted in tests/test_helm73_ollama_monitor.py.)

AST-namespace pattern from tests/test_helm248_tier_timeout.py: only the named nodes are
compiled, so the proxy module is never imported and nothing touches the network.
"""
import ast
import json
import os
import urllib
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())


def _exec(nodes, ns):
    mod = ast.Module(body=list(nodes), type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 - harness precedent (test_helm248)
    return ns


def test_presi_chat_id_has_no_fallback_and_send_skips(monkeypatch):
    for k in ("HELM_PRESI_CHAT_ID", "HELM_PRESI_BOT_TOKEN", "AGENT_BOT_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    wanted = {"_presi_chat_id", "_presi_bot_token", "_tg_send_presi"}
    funcs = [n for n in _TREE.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {f.name for f in funcs} == wanted
    events = []
    ns = _exec(funcs, {"os": os, "json": json, "urllib": urllib,
                       "_conf": {"PRESI_BOT_TOKEN": "t"},  # token present: only the chat id is missing
                       "log_line": lambda ev: events.append(dict(ev))})
    assert ns["_presi_chat_id"]() == ""
    assert ns["_tg_send_presi"]("x") is False
    assert events == [{"event": "presi_cloud_approval_no_credentials",
                       "have_token": True, "have_chat_id": False}]


def test_embeddings_ollama_address_comes_from_conf(monkeypatch):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.delenv("OLLAMA_PORT", raising=False)
    handler = next(n for n in _TREE.body if isinstance(n, ast.ClassDef) and n.name == "Handler")
    meth = next(n for n in handler.body
                if isinstance(n, ast.FunctionDef) and n.name == "_handle_embeddings")
    assigns = [n for n in ast.walk(meth) if isinstance(n, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id in ("ollama_host", "ollama_port")
                       for t in n.targets)]
    assert len(assigns) == 2
    ns = _exec(assigns, {"os": os, "_conf": {"OLLAMA_HOST": "ollama.test", "OLLAMA_PORT": "11500"}})
    assert (ns["ollama_host"], ns["ollama_port"]) == ("ollama.test", "11500")
