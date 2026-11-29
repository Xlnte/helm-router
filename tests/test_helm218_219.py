"""HELM-218 / HELM-219 tests (v2.13).

HELM-218: helm-warm-pin goes THROUGH HELM (agent helm-warm-pin): keep_alive:-1
survives, exempt in TESTING isolation, memory-critical in the thermal gate (admitted
at RED), and the deploy script no longer talks to Ollama :11434.

HELM-219: Ollama pools. A tier with `base_url` sends chat there; without it the call is
unchanged. ThermalGate per-backend slot scopes (tiny pool 6/6/3/0, main unchanged).

Same safety pattern as the other suites: the proxy is never imported; functions are
AST-extracted and exec'd in an isolated namespace (no network, no config reads).

Run:  python3 -m pytest /srv/helm/tests/test_helm218_219.py -q
"""
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helm_thermal_pressure as T            # noqa: E402
import test_helm114_isolation as I                # noqa: E402
import test_st004_wr_wait as W                    # noqa: E402

_REPO = Path(__file__).resolve().parent.parent
GONE = lambda: False                              # noqa: E731 — alive() => waiter drops, never blocks


@pytest.fixture
def tns(monkeypatch):
    for k in list(T.os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    ns = T._load_namespace()
    ns["urllib"] = urllib                          # the proxy imports it at module level
    return ns


@pytest.fixture
def ins(tmp_path, monkeypatch):
    return I._load(tmp_path, monkeypatch)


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


# ------------------------------------------------------------------ HELM-218 --

def test_warm_pin_keep_alive_survives_for_its_agent_only(ins):
    fwd = {"model": "nomic-embed-text", "input": "pin"}
    assert ins["_embed_apply_keep_alive"](fwd, {"keep_alive": -1}, "helm-warm-pin") is True
    assert fwd["keep_alive"] == -1
    fwd = {"model": "nomic-embed-text", "input": "pin"}
    assert ins["_embed_apply_keep_alive"](fwd, {"keep_alive": -1}, "example-grader-embed") is False
    assert "keep_alive" not in fwd


def test_warm_pin_is_admitted_in_testing_isolation(ins):
    st, _ = ins["_isolation_activate"]("TESTING", owner="t", run_id="bench-218")
    assert st == 200
    assert ins["_isolation_exempt"]("helm-warm-pin") is True
    assert ins["_isolation_decision"]("helm-warm-pin") is False        # not refused
    assert ins["_isolation_admit"]("helm-warm-pin", model="nomic-embed-text", path="/api/embed") is None
    assert ins["_isolation_decision"]("example-grader-embed") is True          # control: others still refused


def test_warm_pin_is_memory_critical_and_runs_at_red(tns):
    assert tns["_is_memory_critical_caller"]("helm-warm-pin") is True
    assert tns["_is_memory_critical_caller"]("example-grader-embed") is False
    g = tns["ThermalGate"]()
    g.configure("RED", 0, None, 5, 95.0, memory_reserve=1)
    assert _refused(g)                                                  # non-memory: held at RED
    _take(g, 1, memory=tns["_is_memory_critical_caller"]("helm-warm-pin"))   # pin: admitted via reserve


def test_warm_pin_script_goes_through_helm_not_ollama():
    src = (_REPO / "deploy" / "bin" / "helm-warm-pin.sh").read_text()
    code = "\n".join(ln for ln in src.splitlines() if not ln.strip().startswith("#"))
    assert "127.0.0.1:18790" in code and "/api/embed" in code
    assert "11434" not in code
    assert 'AGENT=helm-warm-pin' in code and '"agent_id":"%s"' in code and "X-HELM-Agent: $AGENT" in code
    assert "\"keep_alive\":-1" in code
    # HELM-237 (20261029): the pin covers qwen3-embedding only; nomic/mxbai left with the exit waves
    # (full roster assertions: tests/test_helm237_embed_exit.py).
    assert "qwen3-embedding:0.6b-q8_0" in code
    for m in ("nomic-embed-text", "mxbai-embed-large"):
        assert m not in code


# ------------------------------------------------------------------ HELM-219 --

def test_tier_with_base_url_routes_there_without_goes_to_11434():
    ns = W._load_namespace()
    ns["urllib"] = W._FakeUrllib
    payload = {"messages": [{"role": "user", "content": "x"}]}
    with pytest.raises(W._WireCaptured) as cap:
        ns["_call_ollama"]("m", dict(payload), base_url="http://127.0.0.1:11535")
    assert cap.value.url == "http://127.0.0.1:11535/api/chat"
    with pytest.raises(W._WireCaptured) as cap:
        ns["_call_ollama"]("m", dict(payload))
    assert cap.value.url == "http://127.0.0.1:11434/api/chat"


def test_tier_ollama_base_parse(tns):
    f = tns["_tier_ollama_base"]
    assert f({"provider": "ollama", "model": "m"}) == (None, "ollama")           # absent = today
    assert f({"base_url": "http://127.0.0.1:11535", "backend": "Tiny"}) == ("http://127.0.0.1:11535", "tiny")
    assert f({"base_url": "http://127.0.0.1:11535"}) == ("http://127.0.0.1:11535", "port11535")
    for bad in ("http://10.0.0.5:11535", "https://127.0.0.1:11535", "http://127.0.0.1", "garbage"):
        del tns["_events"][:]
        assert f({"key": "T", "base_url": bad}) == (None, "ollama")             # loud + default
        assert tns["_events"][0]["event"] == "tier_base_url_invalid"


def test_backend_labels_from_routes(tns):
    assert tns["_thermal_backend_labels"]() == []
    tns["_routes"] = {"tiers": {
        "A": {"base_url": "http://127.0.0.1:11535", "backend": "tiny"},
        "B": {"base_url": "http://127.0.0.1:11535", "backend": "Tiny"},
        "C": {"model": "x"}, "D": {"base_url": "http://127.0.0.1:1"}}}             # D: no label -> no scope
    assert tns["_thermal_backend_labels"]() == ["tiny"]


@pytest.mark.parametrize("zone,expect", [("GREEN", 6), ("YELLOW", 6), ("ORANGE", 3), ("RED", 0), ("UNKNOWN", 1)])
def test_tiny_default_limits(tns, zone, expect):
    assert tns["_thermal_backend_limits_for"](zone, ["tiny"], True) == {"tiny": (expect, None)}


def test_backend_limit_env_override_unknown_label_and_off(tns, monkeypatch):
    monkeypatch.setenv("HELM_THERMAL_LIMIT_GREEN_TINY", "8")
    assert tns["_thermal_backend_limits_for"]("GREEN", ["tiny"], True) == {"tiny": (8, None)}
    assert tns["_thermal_backend_limits_for"]("GREEN", ["large"], True) == {}       # no default, no env: shared
    monkeypatch.setenv("HELM_THERMAL_LIMIT_ORANGE_LARGE", "1")
    assert tns["_thermal_backend_limits_for"]("ORANGE", ["large"], True) == {"large": (1, None)}
    assert tns["_thermal_backend_limits_for"]("GREEN", ["tiny"], False) == {}       # kill switch


def test_tiny_6_admitted_while_main_4_is_also_full(tns):
    g = tns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1, backend_limits={"tiny": (6, None)})
    _take(g, 4)                                   # main full
    assert _refused(g)
    _take(g, 6, backend="tiny")                   # tiny still has its own 6
    assert _refused(g, backend="tiny")
    s = g.snapshot()
    assert s["inflight"] == 10 and s["inflight_by_backend"] == {"ollama": 4, "tiny": 6}
    assert s["backend_limits"]["tiny"] == {"limit": 6, "low_limit": None, "inflight": 6}


def test_tiny_does_not_consume_main_slots(tns):
    g = tns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1, backend_limits={"tiny": (6, None)})
    _take(g, 6, backend="tiny")
    _take(g, 4)                                   # main unaffected by the 6 tiny in flight


def test_zone_limits_orange_and_red_per_backend(tns):
    g = tns["ThermalGate"]()
    g.configure("ORANGE", 2, None, 5, 90.0, memory_reserve=1, backend_limits={"tiny": (3, None)})
    _take(g, 2)
    assert _refused(g)
    _take(g, 3, backend="tiny")
    assert _refused(g, backend="tiny")
    # RED: both zero for ordinary callers, memory reserve still runs (HELM-216: RED only)
    g = tns["ThermalGate"]()
    g.configure("RED", 0, None, 5, 95.0, memory_reserve=1, backend_limits={"tiny": (0, None)})
    assert _refused(g) and _refused(g, backend="tiny")
    main_tok = _take(g, 1, memory=True)           # memory on main: the reserve
    assert _refused(g, memory=True)
    # review FIX-NOW 1: the reserve is box-wide, not per pool. With one memory job
    # already running on main, a memory caller on the pool must NOT get a second reserve
    # slot (decision 20261008: in RED exactly the reserve runs). It gets in once main releases.
    assert _refused(g, backend="tiny", memory=True)
    assert _refused(g, backend="tiny")
    g.release(main_tok[0])
    pool_tok = _take(g, 1, backend="tiny", memory=True)   # reserve now free: pool memory runs
    assert _refused(g, memory=True)               # ...and main memory waits for it
    g.release(pool_tok[0])
    _take(g, 1, memory=True)                      # release on the pool decremented the right scope


def test_no_reserve_outside_red_for_backend(tns):
    g = tns["ThermalGate"]()
    g.configure("ORANGE", 2, None, 5, 90.0, memory_reserve=1, backend_limits={"tiny": (3, None)})
    _take(g, 3, backend="tiny")                   # reserve is RED-only: all 3 usable by anyone
    assert _refused(g, backend="tiny", memory=True)


def test_release_frees_only_its_scope_and_clears_counters(tns):
    g = tns["ThermalGate"]()
    g.configure("GREEN", 1, None, 5, 80.0, backend_limits={"tiny": (1, None)})
    m = _take(g, 1, memory=True)
    t = _take(g, 1, backend="tiny", memory=True)
    assert _refused(g) and _refused(g, backend="tiny")
    g.release(t[0])
    _take(g, 1, backend="tiny")
    g.release(m[0])
    s = g.snapshot()
    assert s["inflight_memory"] == 0 and s["inflight_by_backend"] == {"tiny": 1}
    assert g._inflight_memory_by_backend == {} and g._inflight_low_by_backend == {}


def test_no_backend_limits_is_pre_219_behaviour(tns):
    g = tns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 80.0, memory_reserve=1)
    _take(g, 3, backend="tiny")                   # unlabelled/unconfigured backend shares the box-wide limit
    _take(g, 1)
    assert _refused(g) and _refused(g, backend="tiny")
    assert g.snapshot()["backend_limits"] == {}


def test_configure_clears_backend_limits_when_gate_off(tns):
    g = tns["ThermalGate"]()
    g.configure("GREEN", 4, None, 5, 80.0, backend_limits={"tiny": (6, None)})
    g.configure("UNKNOWN", None, None, 5, None)
    assert g.snapshot()["backend_limits"] == {}


def test_thermal_update_configures_backend_scope_from_routes(tns, tmp_path):
    tns["_routes"] = {"tiers": {"LOCAL_UNFILTERED_FAST": {"base_url": "http://127.0.0.1:11535", "backend": "tiny"}}}
    T._point_zones_at(tns, T._write_zones(tmp_path, [60.0]))
    out = tns["_thermal_update"](1000.0)
    assert out["thermal_gate_state"] == "GREEN"
    snap = tns["_THERMAL_GATE"].snapshot()
    assert snap["backend_limits"]["tiny"]["limit"] == 6
    tns["_routes"] = {"tiers": {}}                # tier pointed back at main -> scope disappears
    tns["_thermal_update"](1100.0, force=True)
    assert tns["_THERMAL_GATE"].snapshot()["backend_limits"] == {}


def test_waiting_room_key_cap_only_for_pool_key(tns):
    wr = tns["WaitingRoom"](cap=4, admit_timeout=1.0)
    wr.set_key_cap("m@tiny", 6)
    assert wr.effective_cap("m") == 4 and wr.effective_cap("m@tiny") == 6 and wr.effective_cap() == 4
    wr.set_thermal_cap(2)
    assert wr.effective_cap("m@tiny") == 2         # a legacy thermal ceiling still lowers it
    for _ in range(6):
        pass
    wr.set_thermal_cap(None)
    for _ in range(6):
        assert wr.admit("m@tiny", 2) is True
    assert wr.snapshot()["inflight"]["m@tiny"] == 6


def test_helm_routes_documents_base_url_optional():
    txt = (_REPO / "config" / "helm-routes.yaml.example").read_text()
    assert "base_url" in txt                       # documented in the header comment
    import yaml
    d = yaml.safe_load(txt)
    from _shipped_config import shipped_tiers      # HELM-285/289: TEST_* ignored; base_url legal with backend:
    shipped_tiers(d)                               # raises on a base_url tier without backend


def test_shipped_tiers_ignores_test_prefix():
    from _shipped_config import shipped_tiers
    got = shipped_tiers({"tiers": {"TEST_X": {"base_url": "http://x"}, "LOCAL_A": {"model": "m"}, "bad": "str"}})
    assert list(got) == ["LOCAL_A"]


def test_shipped_tiers_rejects_base_url_without_backend():
    from _shipped_config import shipped_tiers
    with pytest.raises(ValueError):
        shipped_tiers({"tiers": {"LOCAL_A": {"base_url": "http://127.0.0.1:11535"}}})
    assert "LOCAL_B" in shipped_tiers({"tiers": {"LOCAL_B": {"base_url": "http://127.0.0.1:11535", "backend": "tiny"}}})
