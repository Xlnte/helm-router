"""HELM-241 (R2 S-3): unattributed-caller counters (AST-extracted; proxy never imported)."""
import ast
import collections
import os
import threading
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_FUNCS = {"_identity_record", "_identity_status", "_prio_num", "_identity_deployment_labels",
          "_untagged_v1_identity", "_conf_csv"}
_CONSTS = {"_IDENTITY_IP_MAX", "_IDENTITY_DEPLOYMENT_LABELS", "_IDENTITY_STATS"}


def _ns(conf=None):
    keep = []
    for n in ast.parse(_SRC.read_text()).body:
        if isinstance(n, ast.FunctionDef) and n.name in _FUNCS:
            keep.append(n)
        elif isinstance(n, ast.Assign) and {t.id for t in n.targets if isinstance(t, ast.Name)} & _CONSTS:
            keep.append(n)
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)
    events = []
    ns = {"threading": threading, "_collections": collections, "log_line": events.append, "_events": events,
          "os": os, "_conf": dict(conf or {})}
    exec(compile(mod, str(_SRC), "exec"), ns)  # noqa: S102 - harness precedent
    return ns


class _H:
    def __init__(self, ip):
        self.client_address = (ip, 1234)


def _id(agent, src, prio=None):
    return {"agent_id": agent, "id_source": src, "priority": prio}


def test_unattributed_counted_by_lounge_and_ip(monkeypatch):
    monkeypatch.delenv("HELM_UNTAGGED_V1_IDENTITY", raising=False)
    ns = _ns({"HELM_UNTAGGED_V1_IDENTITY": "reference-memory"})   # HELM-408 D6: the minted id is a key
    rec = ns["_identity_record"]
    rec(_id("unknown", "fallback", 5), _H("10.0.0.9"))
    rec(_id("unknown", "fallback", 5), _H("10.0.0.9"))
    rec(_id("legacy-generate", "fallback", None), _H("10.0.0.7"))   # unset priority -> P6
    rec(_id("reference-memory", "fallback", 1), _H("172.19.0.2"))   # deployment identity: not counted
    rec(_id("example-attributed", "agent_id", 2), _H("127.0.0.1"))               # attributed: only the total
    st = ns["_identity_status"]()
    assert st["total"] == 5 and st["unattributed_total"] == 3
    assert st["unattributed_by_lounge"]["P5"] == 2 and st["unattributed_by_lounge"]["P6"] == 1
    assert st["unattributed_by_ip"] == {"10.0.0.9": 2, "10.0.0.7": 1}
    assert st["record_errors"] == 0


def test_unattributed_ip_map_is_bounded():
    ns = _ns()
    for i in range(ns["_IDENTITY_IP_MAX"] + 20):
        ns["_identity_record"](_id("unknown", "fallback", 3), _H(f"10.1.{i // 250}.{i % 250}"))
    st = ns["_identity_status"]()
    assert len(st["unattributed_by_ip"]) == ns["_IDENTITY_IP_MAX"]
    assert st["unattributed_total"] == ns["_IDENTITY_IP_MAX"] + 20     # the total never loses counts
    assert "10.1.0.0" not in st["unattributed_by_ip"]                  # oldest evicted


def test_untagged_identity_unset_counts_legacy_as_unattributed(monkeypatch):
    """HELM-408 D6: with no HELM_UNTAGGED_V1_IDENTITY the untagged /v1 chat stamp is "legacy", which is
    NOT a deployment identity, so the counter reports it; helm-warm-pin stays exempt."""
    monkeypatch.delenv("HELM_UNTAGGED_V1_IDENTITY", raising=False)
    ns = _ns()
    ns["_identity_record"](_id("legacy", "fallback", 6), _H("10.0.0.5"))
    ns["_identity_record"](_id("helm-warm-pin", "fallback", 2), _H("127.0.0.1"))
    ns["_identity_record"](_id("reference-memory", "fallback", 2), _H("10.0.0.6"))
    st = ns["_identity_status"]()
    assert st["unattributed_total"] == 2 and st["unattributed_by_ip"] == {"10.0.0.5": 1, "10.0.0.6": 1}
