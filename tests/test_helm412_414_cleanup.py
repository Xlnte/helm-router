"""HELM-412 / HELM-414: one HELM_CC_JOB_DIR default; deprecated LOCAL / local_only aliases still read, with a warning.

The proxy is never imported: the functions under test are AST-extracted and exec'd with stubs (house pattern)."""
import ast
import os
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SRC = (_ROOT / "helm-proxy-v2.py").read_text()


def _ns(*funcs, **extra):
    tree = ast.parse(_SRC)
    keep = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in funcs:
            keep.append(n)
        elif isinstance(n, ast.Assign) and any(getattr(t, "id", None) in (
                "_SPARK_ONLY_TRUTHY", "_DEFAULT_LLM_ACCESS", "_alias_warned", "_CC_JOB_DIR_FALLBACK") for t in n.targets):
            keep.append(n)
    ns = {"os": os, "logged": [], "_HELM_HOME": str(_ROOT)}   # HELM-494: _CC_JOB_DIR_FALLBACK reads it
    ns["log_line"] = ns["logged"].append
    ns.update(extra)
    exec(compile(ast.Module(keep, []), "proxy", "exec"), ns)
    return ns


def test_cc_job_dir_default_is_one_constant(monkeypatch):
    assert _SRC.count('"claude-code-jobs", "pending"') == 1
    ns = _ns("_cc_job_dir_default", _HELM_HOME="/inst")      # HELM-494: under the install dir
    monkeypatch.delenv("HELM_CC_JOB_DIR", raising=False)
    assert ns["_cc_job_dir_default"]() == "/inst/data/claude-code-jobs/pending"
    monkeypatch.setenv("HELM_CC_JOB_DIR", "/x/y")
    assert ns["_cc_job_dir_default"]() == "/x/y"


def test_uninstall_bad_takes_its_path_as_an_argument():
    s = (_ROOT / "deploy" / "uninstall.sh").read_text()
    assert "bad() { BAD+=(\"$2\"); SKIP[$1]=1; }" in s and "SKIP[$p]=1" not in s


def test_local_only_is_a_warned_alias_of_spark_only(monkeypatch):
    monkeypatch.delenv("USE_SPARK_LLMS_ONLY", raising=False)
    ns = _ns("_spark_only_enabled", "_warn_alias_once", _routes={"local_only": True})
    assert ns["_spark_only_enabled"]() is True and ns["_spark_only_enabled"]() is True
    assert len(ns["logged"]) == 1 and ns["logged"][0]["alias"] == "routes.local_only"
    ns2 = _ns("_spark_only_enabled", "_warn_alias_once", _routes={"spark_only": False})
    assert ns2["_spark_only_enabled"]() is False and not ns2["logged"]


def test_llm_access_LOCAL_is_a_warned_alias_of_FORGE():
    ns = _ns("resolve_app_llm_access", "_warn_alias_once",
             _apps={"default": {"llm_access": ["free", "LOCAL"]}})
    assert ns["resolve_app_llm_access"](None) == ["free", "FORGE"]
    assert ns["logged"][0]["use"] == "FORGE"
    ns = _ns("resolve_app_llm_access", "_warn_alias_once", _apps={"default": {"llm_access": ["FORGE"]}})
    assert ns["resolve_app_llm_access"]("x") == ["FORGE"] and not ns["logged"]
