"""HELM-253 (R2 S-2): ThermalGate wait + scope on chat route events.

Harness: the proxy is never imported; functions are AST-extracted (see test_st004_wr_wait.py).
Run:  python3 -m pytest tests/test_helm253_gate_wait.py -q
"""
import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"


def _fn_src(name):
    src = _SRC.read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == name)
    return src, ast.get_source_segment(src, node)


def _ns():
    src, seg = _fn_src("_gate_wait_fields")
    ns = {}
    exec(seg, ns)  # noqa: S102 — harness precedent
    return ns


def test_route_event_carries_gate_wait_and_scope():
    # dispatch() times the gate and stamps the payload; all three chat events spread the helper.
    src, d = _fn_src("dispatch")
    assert d.index("_gate_t0 = time.monotonic()") < d.index("_thermal_slot_acquire(_p2_agent_id")
    assert 'payload["_gate_wait_ms"] = int((time.monotonic() - _gate_t0) * 1000)' in d
    assert 'payload["_gate_scope"] = _tier_backend or "ollama"' in d
    assert src.count("**_gate_wait_fields(") == 3          # route, legacy_generate, legacy_route
    f = _ns()["_gate_wait_fields"]
    assert f({"_gate_wait_ms": 52, "_gate_scope": "tiny"}) == {"gate_wait_ms": 52, "gate_scope": "tiny"}
    assert f({}) == {} and f(None) == {}                    # never reached the gate: no fake 0


def test_gate_keys_never_reach_the_wire():
    ns = {}
    exec(next(ast.get_source_segment(_SRC.read_text(), n) for n in ast.parse(_SRC.read_text()).body
              if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_WR_PAYLOAD_KEYS" for t in n.targets)), ns)  # noqa: S102
    assert {"_gate_wait_ms", "_gate_scope"} <= set(ns["_WR_PAYLOAD_KEYS"])
