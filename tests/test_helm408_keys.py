"""HELM-408 (D1-D8, D10, D12): deployment-specific code defaults became config keys with generic defaults.

For each key: unset => the generic default; set => the deployment value is honoured. AST-namespace harness
(tests/test_helm329_public_defaults.py): only the named nodes are compiled, the proxy is never imported.
"""
import ast
import os
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_TREE = ast.parse(_SRC.read_text())
_FUNCS = {"_conf_csv", "_agent_is_crm_caller", "_agent_is_sovereignty_blocked", "_agent_is_memory_floor",
          "_alertlib_ensure_path", "_isolation_known_gpu_tenants",
          "_residency_conf", "_memory_roster_fallback", "_pinned_local_tokens_n", "_pinned_local_tokens_check",
          "_untagged_v1_identity", "_untagged_chat_fallback_id", "_untagged_embed_fallback_id",
          "_is_untagged_memory_embed_model", "_identity_deployment_labels"}
_CONSTS = {"_CLOUD_ESCAPE_SOVEREIGNTY_BLOCK", "_CRM_IDENTITY_TOKENS", "_PINNED_LOCAL_TOKENS_DEFAULT",
           "_MINIMAX_MEMORY_FLOOR", "_RESIDENCY_DEFAULTS", "_MEMORY_ROSTER_FALLBACK", "_MEMORY_ROSTER_MIN",
           "_MEMORY_ROSTER_MAX", "_MEMORY_ROSTER_FALLBACK_OOB_LOGGED", "_PINNED_LOCAL_EMPTY_LOGGED",
           "_IDENTITY_DEPLOYMENT_LABELS"}


def _ns(conf=None, memory_critical=False):
    nodes = []
    for n in _TREE.body:
        if isinstance(n, ast.FunctionDef) and n.name in _FUNCS:
            nodes.append(n)
        elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in _CONSTS for t in n.targets):
            nodes.append(n)
    mod = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {"os": os, "sys": sys, "_conf": dict(conf or {}), "_routes": {}, "_events": [],
          "log_line": lambda ev: ns["_events"].append(dict(ev)),
          "_conf_bad_value": lambda key, val, default, exc: default}
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 - harness precedent (test_helm329)
    if "_is_memory_critical_caller" not in ns:
        ns["_is_memory_critical_caller"] = lambda a: memory_critical
    return ns


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("HELM_CLOUD_MEMORY_FLOOR", "HELM_CLOUD_SOVEREIGNTY_BLOCK", "HELM_PINNED_LOCAL_TOKENS",
              "HELM_ALERTLIB_PATH", "HELM_MEMORY_ROSTER_FALLBACK", "HELM_ISOLATION_KNOWN_GPU_TENANTS", "HELM_RESIDENCY_KNOWN_GPU_PROCS",
              "HELM_UNTAGGED_V1_IDENTITY"):
        monkeypatch.delenv(k, raising=False)


def test_d2_memory_floor_default_is_generic_and_key_extends_it():
    ns = _ns()
    f = ns["_agent_is_memory_floor"]
    assert f("example-memory-index") is True and f("embed-probe") is True and f("example-grader") is False
    assert f("ref-index") is False                            # the reference ids are not in the public default
    ns = _ns({"HELM_CLOUD_MEMORY_FLOOR": "Reference-Memory, ref-index , embed # reference deployment"})
    assert ns["_agent_is_memory_floor"]("reference-memory-search") is True
    assert ns["_agent_is_memory_floor"]("example-memory-index") is False   # the key REPLACES the default list


def test_d3_sovereignty_block_default_and_key():
    ns = _ns()
    assert ns["_agent_is_sovereignty_blocked"]("example-memory") is True
    assert ns["_agent_is_sovereignty_blocked"]("example-grader") is False
    ns = _ns({"HELM_CLOUD_SOVEREIGNTY_BLOCK": "reference-memory,reference_crm"})
    assert ns["_agent_is_sovereignty_blocked"]("reference-memory-x") is True
    assert ns["_agent_is_sovereignty_blocked"]("reference_crm-sync") is True


def test_d4_crm_identity_tokens_keep_matching_without_the_literal_name():
    f = _ns()["_agent_is_crm_caller"]
    assert f("example_crm-sync") is True and f("xyz_crm") is True and f("crm") is True
    assert f("example_crm") is True                # contains "_crm": the dropped literal name changes nothing
    assert f("acrmb") is False


def test_d7_d8_known_gpu_defaults_are_helm_only_and_keys_restore_the_deployment_lists():
    ns = _ns()
    assert ns["_residency_conf"]("HELM_RESIDENCY_KNOWN_GPU_PROCS") == "llama-server,ollama"
    assert ns["_isolation_known_gpu_tenants"]() == ["helm-hf-worker"]
    ns = _ns({"HELM_RESIDENCY_KNOWN_GPU_PROCS": "llama-server,ollama,/opt/example-index/",
              "HELM_ISOLATION_KNOWN_GPU_TENANTS": "/opt/example-stt/,/opt/example-index/,/srv/helm-hf-worker/"})
    assert ns["_residency_conf"]("HELM_RESIDENCY_KNOWN_GPU_PROCS").endswith("/opt/example-index/")
    assert ns["_isolation_known_gpu_tenants"]() == ["/opt/example-stt/", "/opt/example-index/", "/srv/helm-hf-worker/"]


def test_d10_alertlib_path_only_when_configured(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    before = list(sys.path)
    _ns()["_alertlib_ensure_path"]()
    assert sys.path == before                            # unset: nothing inserted (import falls back to the normal path)
    _ns({"HELM_ALERTLIB_PATH": "/opt/example-alert"})["_alertlib_ensure_path"]()
    assert sys.path[0] == "/opt/example-alert"
    monkeypatch.setenv("HELM_ALERTLIB_PATH", "/opt/env-alert")
    _ns({"HELM_ALERTLIB_PATH": "/opt/example-alert"})["_alertlib_ensure_path"]()
    assert sys.path[0] == "/opt/env-alert"               # env wins over helm.conf


def test_d1_memory_roster_fallback_default_key_and_bounds():
    ns = _ns()
    assert ns["_memory_roster_fallback"]() == tuple(ns["_MEMORY_ROSTER_FALLBACK"])
    assert "example-memory" in ns["_memory_roster_fallback"]()
    ns = _ns({"HELM_MEMORY_ROSTER_FALLBACK": "Reference-Memory, ref-search,ref-augment # deployment ids"})
    assert ns["_memory_roster_fallback"]() == ("reference-memory", "ref-search", "ref-augment")
    for bad in ("only-one", ",".join(f"t{i}" for i in range(9))):        # outside MIN..MAX: ignored, logged once
        ns = _ns({"HELM_MEMORY_ROSTER_FALLBACK": bad})
        assert ns["_memory_roster_fallback"]() == tuple(ns["_MEMORY_ROSTER_FALLBACK"])
        ns["_memory_roster_fallback"]()
        assert [e["event"] for e in ns["_events"]] == ["memory_roster_fallback_out_of_bounds"]


def test_d5_pinned_local_tokens_default_empty_key_pins_and_warning_fires_once():
    ns = _ns()
    assert ns["_PINNED_LOCAL_TOKENS_DEFAULT"] == () and ns["_pinned_local_tokens_n"]() == 0
    ns["_routes"]["abliterated_only"] = {"agent_substrings": ["example-cabinet:"]}
    ns["_pinned_local_tokens_check"]()
    ns["_pinned_local_tokens_check"]()
    assert [e["event"] for e in ns["_events"]] == ["pinned_local_tokens_empty"]      # once per condition
    ns["_conf"]["HELM_PINNED_LOCAL_TOKENS"] = "Example-Cabinet, example-dispatcher"
    ns["_pinned_local_tokens_check"]()
    assert ns["_pinned_local_tokens_n"]() == 2 and len(ns["_events"]) == 1             # configured: no new warning
    ns = _ns()                                                                          # empty AND no routes pin: nothing to warn about
    ns["_pinned_local_tokens_check"]()
    assert ns["_events"] == []


def test_d12_search_tenant_fixed_list_is_generic():
    sys.path.insert(0, str(_SRC.parent))
    from lib.helm_search import outbound
    assert outbound._TENANT_FIXED == ("/srv/", "/home/", "helm-proxy")


def test_d6_untagged_chat_identity_default_legacy_and_key_restores_the_minted_identity(monkeypatch):
    """Public default: an untagged /v1/chat/completions caller is "legacy" (P6), like /api/chat; it no
    longer inherits a memory-critical identity. The key restores the deployment's minted identity."""
    ns = _ns()
    chat = ns["_untagged_chat_fallback_id"]
    assert ns["_untagged_v1_identity"]() == ""
    assert chat("/v1/chat/completions") == "legacy" and chat("/api/chat") == "legacy"
    assert ns["_identity_deployment_labels"]() == ("helm-warm-pin",)      # "legacy" stays counted as unattributed
    ns = _ns({"HELM_UNTAGGED_V1_IDENTITY": " Reference-Memory # the deployment's untagged client"})
    chat = ns["_untagged_chat_fallback_id"]
    assert chat("/v1/chat/completions") == "reference-memory"
    assert chat("/api/chat") == "legacy"                                  # /api/chat never mints an identity
    assert ns["_identity_deployment_labels"]() == ("reference-memory", "helm-warm-pin")
    monkeypatch.setenv("HELM_UNTAGGED_V1_IDENTITY", "env-memory")
    assert ns["_untagged_chat_fallback_id"]("/v1/chat/completions") == "env-memory"   # env wins over helm.conf


def test_d6_untagged_embed_identity_default_embed_and_key_restores_the_minted_identity():
    ns = _ns()
    emb = ns["_untagged_embed_fallback_id"]
    assert emb("/v1/embeddings", "nomic-embed-text") == "embed"           # unset: no identity is minted
    assert emb("/v1/embeddings", "mxbai-embed-large") == "embed"
    ns = _ns({"HELM_UNTAGGED_V1_IDENTITY": "reference-memory"})
    emb = ns["_untagged_embed_fallback_id"]
    assert emb("/v1/embeddings", "nomic-embed-text:latest") == "reference-memory"
    assert emb("/v1/embeddings", "helm/embed") == "embed"                 # HELM-237: other vector space
    assert emb("/v1/embeddings", "mxbai-embed-large") == "embed"
    assert emb("/api/embed", "nomic-embed-text") == "embed"               # only the OpenAI-shape path mints
