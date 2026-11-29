"""HELM-231 tests (v2.16): embeds route to a dedicated Ollama pool when configured.

Same safety pattern as the other suites: the proxy is never imported; `_embed_pool_base`
and `_tier_ollama_base` are AST-extracted and exec'd in an isolated namespace with an
injected `_conf` and `log_line`. A source-level check pins that `_handle_embeddings`
builds its forward URL from `_embed_pool_base()` and stamps `backend` on the embed event.
Run:  python3 -m pytest /srv/helm/tests/test_helm231_embed_pool.py -q
"""
import ast
import os
import urllib.parse
from pathlib import Path

import pytest

_SRC = Path(os.environ.get("HELM_THERMAL_SRC") or
            Path(__file__).resolve().parent.parent / "helm-proxy-v2.py")
_WANTED_FUNCS = {"_embed_pool_base", "_tier_ollama_base"}
_WANTED_CONSTS = {"_EMBED_POOL_KEY"}


def _load(conf, env=None):
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in _WANTED_CONSTS for t in node.targets):
            keep.append(node)
    assert {n.name for n in keep if isinstance(n, ast.FunctionDef)} == _WANTED_FUNCS
    logged = []
    ns = {"os": os, "urllib": urllib, "_conf": dict(conf), "log_line": logged.append}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)
    return ns, logged


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("HELM_EMBED_BASE_URL", raising=False)


def test_unset_means_global_ollama_byte_identical():
    ns, logged = _load({})
    assert ns["_embed_pool_base"]() == (None, "ollama")
    ns, logged = _load({"HELM_EMBED_BASE_URL": "   "})
    assert ns["_embed_pool_base"]() == (None, "ollama")
    assert logged == []


def test_loopback_pool_from_helm_conf_with_inline_comment():
    ns, logged = _load({"HELM_EMBED_BASE_URL": "http://127.0.0.1:11536   # HELM-231 embed pool"})
    assert ns["_embed_pool_base"]() == ("http://127.0.0.1:11536", "embed")
    assert logged == []


def test_env_beats_conf(monkeypatch):
    monkeypatch.setenv("HELM_EMBED_BASE_URL", "http://localhost:11537")
    ns, _ = _load({"HELM_EMBED_BASE_URL": "http://127.0.0.1:11536"})
    assert ns["_embed_pool_base"]() == ("http://localhost:11537", "embed")


@pytest.mark.parametrize("bad", ["http://100.64.0.1:11536", "https://127.0.0.1:11536",
                                 "127.0.0.1:11536", "http://127.0.0.1"])
def test_non_loopback_or_malformed_falls_back_loudly(bad):
    ns, logged = _load({"HELM_EMBED_BASE_URL": bad})
    assert ns["_embed_pool_base"]() == (None, "ollama")
    assert len(logged) == 1 and logged[0]["event"] == "tier_base_url_invalid"
    assert logged[0]["tier"] == "EMBED"


def test_handle_embeddings_forwards_via_the_pool_and_stamps_backend():
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_handle_embeddings")
    calls = {ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)}
    assert "_embed_pool_base" in calls
    src = ast.get_source_segment(_SRC.read_text(encoding="utf-8"), fn)
    assert "ollama_url = f\"{_embed_base or f'http://{ollama_host}:{ollama_port}'}/api/embed\"" in src
    assert '"backend": _embed_backend' in src
