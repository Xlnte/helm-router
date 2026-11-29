"""HELM-252 tests (v2.23): the embedding pool gets its own ThermalGate slot scope.

Incident 20261015 23:16-23:42Z: four LOCAL_EXTRACT chats (159-430 s each) held all four
box-wide GREEN slots; 63 memory-critical embeds queued behind them in the ThermalGate
(`client_gone where=thermal_gate inflight=4 limit=4`) and Example-Memory-V2 search p95 reached 24 s,
while `ollama-pool@embed` answered every embed it received in 9-45 ms. Memory reserve is
RED-only (HELM-216), so outside RED a memory embed had no slot of its own.

Fix: `_handle_embeddings` acquires its slot with `backend=<pool label>` when
HELM_EMBED_BASE_URL is set (same mechanism dispatch() uses for a pool tier, HELM-219);
`_thermal_backend_labels()` adds the pool label so `_thermal_update()` configures the scope;
`_BACKEND_LIMIT_DEFAULTS["embed"]` = 4/4/2/0/1 (GREEN/YELLOW/ORANGE/RED/UNKNOWN); embed events
carry `gate_scope` + `gate_wait_ms`. No pool configured: byte-identical to v2.22.

Same safety pattern as the other suites: the proxy is never imported; functions are
AST-extracted and exec'd in an isolated namespace (no network, no config reads).

Run:  python3 -m pytest /srv/helm/tests/test_helm252_embed_gate_scope.py -q
"""
import ast
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helm_thermal_pressure as T            # noqa: E402

_REPO = Path(__file__).resolve().parent.parent
_SRC = _REPO / "helm-proxy-v2.py"
GONE = lambda: False                              # noqa: E731 — alive() => waiter drops, never blocks
POOL = ("http://127.0.0.1:11536", "embed")
NO_POOL = (None, "ollama")


def _ver(text: str) -> tuple:
    """HELM-343 3.4.3: VERSION is dotted (3.4.3); float() broke on the third component from 3.4.1 on."""
    return tuple(int(x) for x in text.strip().split("."))


@pytest.fixture
def tns(monkeypatch):
    for k in list(T.os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    ns = T._load_namespace()
    ns["urllib"] = urllib
    return ns


def _take(g, n, backend="ollama", memory=False, priority=2):
    toks = []
    for _ in range(n):
        tok, info = g.acquire(priority, memory=memory, backend=backend, alive=GONE)
        assert tok is not None, f"expected admit #{len(toks) + 1} on {backend}: {info}"
        toks.append(tok)
    return toks


def _refused(g, backend="ollama", memory=False, priority=2):
    tok, info = g.acquire(priority, memory=memory, backend=backend, alive=GONE)
    if tok is not None:
        g.release(tok)
    return tok is None and info.get("client_gone") is True


# ------------------------------------------------------------ defaults + labels --

@pytest.mark.parametrize("zone,expect", [("GREEN", 4), ("YELLOW", 4), ("ORANGE", 2), ("RED", 0), ("UNKNOWN", 1)])
def test_embed_default_limits(tns, zone, expect):
    assert tns["_thermal_backend_limits_for"](zone, ["embed"], True) == {"embed": (expect, None)}


def test_embed_limit_env_override_and_kill_switch(tns, monkeypatch):
    monkeypatch.setenv("HELM_THERMAL_LIMIT_GREEN_EMBED", "8")
    assert tns["_thermal_backend_limits_for"]("GREEN", ["embed"], True) == {"embed": (8, None)}
    assert tns["_thermal_backend_limits_for"]("GREEN", ["embed"], False) == {}   # gate off: shared scope
    assert tns["_thermal_backend_limits_for"]("GREEN", ["tiny", "embed"], True) == {
        "tiny": (6, None), "embed": (8, None)}


def test_tiny_defaults_unchanged(tns):
    # HELM-219 scope untouched by the new entry.
    assert tns["_BACKEND_LIMIT_DEFAULTS"]["tiny"] == {"GREEN": 6, "YELLOW": 6, "ORANGE": 3, "RED": 0, "UNKNOWN": 1}


def test_labels_without_pool_seam_are_pre_252(tns):
    # The thermal namespace has no _embed_pool_base: exactly HELM-219 behaviour.
    assert "_embed_pool_base" not in tns
    assert tns["_thermal_backend_labels"]() == []
    tns["_routes"] = {"tiers": {"A": {"base_url": "http://127.0.0.1:11535", "backend": "tiny"}}}
    assert tns["_thermal_backend_labels"]() == ["tiny"]


def test_labels_add_the_pool_label_when_configured(tns):
    tns["_routes"] = {"tiers": {"A": {"base_url": "http://127.0.0.1:11535", "backend": "tiny"}}}
    tns["_embed_pool_base"] = lambda: POOL
    assert tns["_thermal_backend_labels"]() == ["tiny", "embed"]
    tns["_embed_pool_base"] = lambda: NO_POOL          # unset/blank/invalid conf -> global Ollama
    assert tns["_thermal_backend_labels"]() == ["tiny"]


def test_labels_do_not_duplicate_or_depend_on_tiers(tns):
    tns["_embed_pool_base"] = lambda: POOL
    assert tns["_thermal_backend_labels"]() == ["embed"]                     # no tiers at all
    tns["_routes"] = {"tiers": {"E": {"base_url": "http://127.0.0.1:11536", "backend": "Embed"}}}
    assert tns["_thermal_backend_labels"]() == ["embed"]                     # same label once


def test_pool_seam_fault_keeps_tier_labels(tns):
    tns["_routes"] = {"tiers": {"A": {"base_url": "http://127.0.0.1:11535", "backend": "tiny"}}}

    def boom():
        raise RuntimeError("conf unreadable")
    tns["_embed_pool_base"] = boom
    assert tns["_thermal_backend_labels"]() == ["tiny"]                      # fault -> embeds share main


# ------------------------------------------------------------------ gate scope --

def test_incident_shape_embed_admitted_while_main_is_full(tns):
    """20261015: 4 long chats on main; a memory embed must not wait behind them."""
    g = tns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 88.9, memory_reserve=1, backend_limits={"embed": (4, None)})
    _take(g, 4)                                               # four LOCAL_EXTRACT chats in flight
    assert _refused(g, backend="ollama", memory=True)         # v2.22 shape: embed on main -> waits
    toks = _take(g, 4, backend="embed", memory=True)          # v2.23: own scope, admitted at once
    assert _refused(g, backend="embed", memory=True)          # pool scope bounded at its limit
    s = g.snapshot()
    assert s["inflight"] == 8 and s["inflight_by_backend"] == {"ollama": 4, "embed": 4}
    assert s["backend_limits"]["embed"] == {"limit": 4, "low_limit": None, "inflight": 4}
    for t in toks:
        g.release(t)
    assert g.snapshot()["inflight_by_backend"] == {"ollama": 4}


def test_embed_scope_does_not_consume_main_slots(tns):
    g = tns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1, backend_limits={"embed": (4, None)})
    _take(g, 4, backend="embed", memory=True)
    _take(g, 4)                                               # main still has all four
    assert _refused(g)


def test_red_embed_scope_zero_memory_runs_on_box_wide_reserve(tns):
    """RED: embed scope is 0 (nothing non-memory runs); a memory embed still runs on the
    box-wide reserve (decision 20261008 'exactly reserve runs'); a second memory job waits."""
    g = tns["ThermalGate"]()
    g.configure("RED", 0, None, 5, 93.5, memory_reserve=1, backend_limits={"embed": (0, None)})
    assert _refused(g, backend="embed", memory=False, priority=6)          # bulk embed waits
    tok = _take(g, 1, backend="embed", memory=True)[0]                     # memory: reserve slot
    assert _refused(g, backend="embed", memory=True)                       # reserve is 1, box-wide
    assert _refused(g, backend="ollama", memory=True)                      # same reserve, other scope
    g.release(tok)
    assert _take(g, 1, backend="ollama", memory=True)                      # freed reserve reusable


def test_orange_embed_scope_two(tns):
    g = tns["ThermalGate"]()
    g.configure("ORANGE", 1, None, 5, 90.0, memory_reserve=1, backend_limits={"embed": (2, None)})
    _take(g, 1)                                               # main's single ORANGE slot
    _take(g, 2, backend="embed", memory=True)
    assert _refused(g, backend="embed", memory=True)


def test_thermal_update_configures_embed_scope_from_pool_conf(tns, tmp_path):
    tns["_routes"] = {"tiers": {}}
    tns["_embed_pool_base"] = lambda: POOL
    T._point_zones_at(tns, T._write_zones(tmp_path, [60.0]))
    out = tns["_thermal_update"](1000.0)
    assert out["thermal_gate_state"] == "GREEN"
    snap = tns["_THERMAL_GATE"].snapshot()
    assert snap["backend_limits"]["embed"] == {"limit": 4, "low_limit": None, "inflight": 0}
    tns["_embed_pool_base"] = lambda: NO_POOL                 # pool switched off -> scope disappears
    tns["_thermal_update"](1100.0, force=True)
    assert tns["_THERMAL_GATE"].snapshot()["backend_limits"] == {}


def test_thermal_update_embed_scope_follows_zone(tns, tmp_path):
    tns["_routes"] = {"tiers": {}}
    tns["_embed_pool_base"] = lambda: POOL
    T._point_zones_at(tns, T._write_zones(tmp_path, [95.0]))  # RED under default thresholds (93)
    out = tns["_thermal_update"](2000.0)
    assert out["thermal_gate_state"] == "RED"
    assert tns["_THERMAL_GATE"].snapshot()["backend_limits"]["embed"]["limit"] == 0


# --------------------------------------------------------------- source pins --

def _embed_handler_src():
    text = _SRC.read_text(encoding="utf-8")
    tree = ast.parse(text)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_handle_embeddings")
    return ast.get_source_segment(text, fn)


def test_handle_embeddings_acquires_the_pool_scope():
    src = _embed_handler_src()
    assert '_gate_scope = _embed_backend if _embed_base else "ollama"' in src
    assert "_thermal_slot_acquire(agent_id, priority, backend=_gate_scope, **_th_lounge)" in src   # R2 O-3: + lounge kwargs (empty when off)
    # The pool base is resolved BEFORE the slot is acquired (the scope depends on it).
    assert src.index("_embed_base, _embed_backend = _embed_pool_base()") < src.index("_thermal_slot_acquire(")
    # No bare acquire left on this path (that was the v2.22 shared-scope call).
    assert "_thermal_slot_acquire(agent_id, priority)\n" not in src


def test_embed_events_carry_gate_scope_and_wait():
    src = _embed_handler_src()
    assert '"gate_scope": _gate_scope' in src and '"gate_wait_ms"' in src
    # success event, the ollama-error embed_fail, both client-gone embed_fails and the
    # HELM-266 contig-gate refusal embed_fail all stamp it
    assert src.count("**_gate_fields") == 5


def test_no_other_ollama_path_lost_its_scope():
    """dispatch() still passes the tier backend; the HF worker still names its own."""
    text = _SRC.read_text(encoding="utf-8")
    assert "_thermal_slot_acquire(_p2_agent_id, eff_priority, backend=_tier_backend, **_th_lounge)" in text   # R2 O-3
    assert "_acq(agent_id, priority, backend=_HF_BACKEND)" in text


def test_version_bumped():
    assert _ver((_REPO / "VERSION").read_text()) >= (2, 24)
