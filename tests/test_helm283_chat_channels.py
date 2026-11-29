"""R2 O-2 (HELM-283): chat channels in dispatch(). `kind: slots` pins the model's WaitingRoom
key to n (refused above today's cap); `kind: processes` picks the least in-flight process after
admission and releases it in the finally; no entry = today's caps exactly (C-9).

dispatch() runs for real, AST-extracted into test_helm148_cloud_gate's namespace (fakes for
the thermal gate, Ollama and the cloud collaborators), plus the channels helpers."""
import ast
import threading
import time
import urllib.parse
import urllib.request

import pytest

import test_helm148_cloud_gate as H

BOLT = "hf.co/unsloth/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF:UD-Q8_K_XL"   # live 20261030: tiny pool, 6 slots
TINY_POOL = "http://127.0.0.1:11535"
TINY_CH2 = "http://127.0.0.1:11545"
TINY_TIER = {"key": "LOCAL_TINY", "provider": "ollama", "model": BOLT,
             "base_url": TINY_POOL, "backend": "tiny"}
MAIN_TIER = {"key": "LOCAL_EMAIL_SUMMARY", "provider": "ollama", "model": BOLT}
_EXTRA_FUNCS = {"_channels_for_model", "_channels_invalid", "_channels_scope_cap",
                "_channels_chat_enabled", "_channels_chat_config", "_channel_pick",
                "_channel_release", "_channel_mark_down", "_channel_probe"}
_EXTRA_CONSTS = {"_CHANNEL_VALUES", "_CHANNEL_DOWN_S", "_CHANNEL_PROBE_TIMEOUT_S",
                 "_channels_lock", "_channels_inflight", "_channels_down_until"}


class _WR(H._WR):
    cap = 4   # WAITING_ROOM_CAP

    def __init__(self):
        super().__init__(True)
        self.caps = []

    def set_key_cap(self, key, cap):
        self.caps.append(("set", key, cap))

    def clear_key_cap(self, key):
        self.caps.append(("clear", key))


@pytest.fixture
def ns(monkeypatch):
    monkeypatch.delenv("HELM_CHANNELS_CHAT_ENABLED", raising=False)
    n = H._load(monkeypatch)
    keep = []
    for node in ast.parse(H._SRC.read_text()).body:
        if isinstance(node, ast.FunctionDef) and node.name in _EXTRA_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in _EXTRA_CONSTS for t in node.targets):
            keep.append(node)
    assert {k.name for k in keep if isinstance(k, ast.FunctionDef)} == _EXTRA_FUNCS
    n.update({"threading": threading, "time": time, "urllib": urllib,
              "_WAITING_ROOM": _WR(),
              # pool GREEN top limit = the pool's OLLAMA_NUM_PARALLEL (tiny 6)
              "_thermal_backend_limits_for": lambda state, backends, own: {
                  b: (6, None) for b in backends if b == "tiny"}})
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(H._SRC), "exec"), n)
    n["_channel_probe"] = lambda base: True
    n["_routes"]["tiers"].update({"LOCAL_TINY": TINY_TIER, "LOCAL_EMAIL_SUMMARY": MAIN_TIER})
    return n


def _channels(ns, models):
    ns["_routes"]["channels"] = {"default": 1, "models": models}


def _run(ns, tier):
    payload = H._payload("p5-app", 5)
    status, body = ns["dispatch"](dict(tier), payload, _monitor_ctx={"agent_id": "p5-app"})
    return status, payload


def test_slots_entry_sets_key_cap(ns):
    _channels(ns, {BOLT: {"kind": "slots", "channels": 4, "per_backend": {"ollama": 2}}})
    status, payload = _run(ns, TINY_TIER)
    assert status == 200 and ns["_WAITING_ROOM"].caps == [("set", f"{BOLT}@tiny", 4)]
    assert (payload["_channels"], payload["_channel_kind"]) == (4, "slots")
    ns["_WAITING_ROOM"].caps.clear()
    _run(ns, MAIN_TIER)                                     # main key stays the plain model (C-9)
    assert ns["_WAITING_ROOM"].caps == [("set", BOLT, 2)]


def test_slots_above_scope_cap_refused_keeps_today(ns):
    _channels(ns, {BOLT: {"kind": "slots", "channels": 8}})
    _run(ns, TINY_TIER)
    _run(ns, TINY_TIER)
    assert ns["_WAITING_ROOM"].caps == [("set", f"{BOLT}@tiny", 6)] * 2   # today's pool cap, never 8
    _run(ns, MAIN_TIER)                                     # 8 > WAITING_ROOM_CAP 4: refused too
    assert len(ns["_WAITING_ROOM"].caps) == 2
    bad = [e for e in ns["_events"] if e.get("event") == "channels_config_invalid"]
    assert [e["backend"] for e in bad] == ["tiny", "ollama"]    # once per (model, backend), not per call
    assert ns["_CHANNELS_INVALID_SEEN"][(BOLT, "tiny", bad[0]["error"])] == 2   # every refusal counted


def test_processes_chat_picks_least_inflight_and_releases_on_error(ns):
    _channels(ns, {BOLT: {"channels": 2, "base_urls": [TINY_POOL, TINY_CH2]}})   # kind inferred: processes
    ns["_channels_inflight"][TINY_POOL] = 1                 # channel 1 busy
    used = []

    def _boom(model, payload, base_url=None, timeout_s=None):
        used.append(base_url)
        raise RuntimeError("socket reset")
    ns["_call_ollama"] = _boom
    with pytest.raises(RuntimeError):
        _run(ns, TINY_TIER)
    assert used == [TINY_CH2]                               # least in flight
    assert ns["_channels_inflight"] == {TINY_POOL: 1}       # the pick was released in the finally
    assert ns["_WAITING_ROOM"].released == 1


def test_no_entry_is_todays_caps(ns):
    _channels(ns, {})
    status, payload = _run(ns, TINY_TIER)
    assert status == 200 and ns["_WAITING_ROOM"].caps == [("set", f"{BOLT}@tiny", 6)]   # pool GREEN top, as today
    assert "_channel_kind" not in payload
    ns["_WAITING_ROOM"].caps.clear()
    _run(ns, MAIN_TIER)
    assert ns["_WAITING_ROOM"].caps == []                   # main: no key cap = WAITING_ROOM_CAP 4
    # a main key pinned by an entry that is later removed goes back to today's cap
    _channels(ns, {BOLT: {"kind": "slots", "channels": 2}})
    _run(ns, MAIN_TIER)
    _channels(ns, {})
    _run(ns, MAIN_TIER)
    _run(ns, MAIN_TIER)
    assert ns["_WAITING_ROOM"].caps == [("set", BOLT, 2), ("clear", BOLT)]
