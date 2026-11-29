"""Channels switch tests (v2.29, 20261027): one model, N parallel Ollama processes.

`channels:` in helm-routes.yaml gives ONE model 1/2/4/8 channels (one Ollama process each,
spread by least in-flight). Default 1 for every model not listed = the v2.28 embed path,
byte-identical. Today only hf.co/mradermacher/harrier-oss-v1-0.6b-GGUF:Q8_0 is channelled (4).

Same safety pattern as the other suites: the proxy is never imported; the channel functions
are AST-extracted and exec'd in an isolated namespace with an injected `_routes`, `log_line`
and probe. No network: `_channel_probe` is replaced by a fake in every test that could call it.
A source-level check pins that `_handle_embeddings` picks a channel at forward time, releases
it in the finally, and stamps `channel`/`channels` on the embed event.

Run:  python3 -m pytest /srv/helm/tests/test_helm_channels.py -q
"""
import ast
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

_SRC = Path(os.environ.get("HELM_THERMAL_SRC") or
            Path(__file__).resolve().parent.parent / "helm-proxy-v2.py")
_WANTED_FUNCS = {"_channels_for_model", "_channel_probe", "_channel_mark_down", "_channel_pick",
                 "_channel_release", "_channels_snapshot", "_channels_config_check",
                 "_tier_ollama_base"}
_WANTED_CONSTS = {"_CHANNEL_VALUES", "_CHANNEL_DOWN_S", "_CHANNEL_PROBE_TIMEOUT_S",
                  "_channels_lock", "_channels_inflight", "_channels_down_until"}
HARRIER = "hf.co/mradermacher/harrier-oss-v1-0.6b-GGUF:Q8_0"
BASES = ["http://127.0.0.1:11536", "http://127.0.0.1:11546",
         "http://127.0.0.1:11547", "http://127.0.0.1:11548"]
LIVE_ROUTES = Path(__file__).resolve().parent.parent / "config" / "helm-routes.yaml.example"  # HELM-320: the shipped template


def _load(routes, probe=None):
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in _WANTED_CONSTS for t in node.targets):
            keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    assert got == _WANTED_FUNCS, f"missing: {_WANTED_FUNCS - got}"
    logged = []
    ns = {"os": os, "urllib": urllib, "time": time, "threading": threading,
          "_routes": routes, "log_line": logged.append}
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)
    # Never touch the network from a test: every probe is the fake (default: everything up).
    ns["_channel_probe"] = probe or (lambda base: True)
    return ns, logged


def _routes(channels=4, bases=BASES, model=HARRIER, default=1, **extra):
    spec = {"channels": channels, "base_urls": list(bases)} if channels is not None else {}
    spec.update(extra)
    return {"channels": {"default": default, "models": {model: spec}}}


# ---------------------------------------------------------------- default = 1, unchanged

def test_model_not_listed_runs_on_one_channel_no_log():
    ns, logged = _load(_routes())
    assert ns["_channels_for_model"]("qwen3-embedding:0.6b-q8_0") == (1, None, [])
    assert ns["_channels_for_model"]("nomic-embed-text") == (1, None, [])
    assert logged == []


def test_no_channels_block_at_all_is_one_channel():
    ns, logged = _load({})
    assert ns["_channels_for_model"](HARRIER) == (1, None, [])
    ns, logged = _load({"channels": None})
    assert ns["_channels_for_model"](HARRIER) == (1, None, [])
    assert logged == []


def test_explicit_channels_one_is_the_default_path():
    ns, logged = _load(_routes(channels=1, bases=[]))
    # R2 O-2: no base_urls = kind slots (one slot; the embed path uses no bases = v2.28 path)
    assert ns["_channels_for_model"](HARRIER) == (1, "slots", [])
    assert logged == []


# ---------------------------------------------------------------- harrier = 4

def test_harrier_gets_four_channels():
    ns, logged = _load(_routes())
    assert ns["_channels_for_model"](HARRIER) == (4, "processes", BASES)
    assert logged == []


def test_live_config_harrier_is_the_only_channelled_model():
    yaml = pytest.importorskip("yaml")
    routes = yaml.safe_load(LIVE_ROUTES.read_text())
    ns, logged = _load(routes)
    models = routes["channels"]["models"]
    assert list(models) == [HARRIER], "decision 20261027: only Harrier is channelled today"
    assert routes["channels"]["default"] == 1
    assert ns["_channels_for_model"](HARRIER) == (4, "processes", BASES)
    for other in ("qwen3-embedding:0.6b-q8_0", "nomic-embed-text", "mxbai-embed-large",
                  "huihui-e2b-16k", "Qwen3.6-abliterated:35b"):
        assert ns["_channels_for_model"](other) == (1, None, [])
    assert logged == []


@pytest.mark.parametrize("n", [2, 8])
def test_other_allowed_values(n):
    bases = [f"http://127.0.0.1:{12000 + i}" for i in range(n)]
    ns, logged = _load(_routes(channels=n, bases=bases))
    assert ns["_channels_for_model"](HARRIER) == (n, "processes", bases)
    assert logged == []


# ---------------------------------------------------------------- bad config -> 1 channel, logged

@pytest.mark.parametrize("bad", [3, 0, 16, "four", -1])
def test_channels_value_outside_1_2_4_8_falls_back(bad):
    ns, logged = _load(_routes(channels=bad))
    assert ns["_channels_for_model"](HARRIER) == (1, None, [])
    assert [e["event"] for e in logged] == ["channels_config_invalid"]


def test_base_urls_count_must_equal_channels():
    ns, logged = _load(_routes(channels=4, bases=BASES[:3]))
    assert ns["_channels_for_model"](HARRIER) == (1, None, [])
    assert logged[-1]["event"] == "channels_config_invalid"
    assert "exactly 4" in logged[-1]["error"]


def test_non_loopback_channel_rejected():
    ns, logged = _load(_routes(channels=2, bases=["http://127.0.0.1:11536", "http://10.0.0.5:11434"]))
    assert ns["_channels_for_model"](HARRIER) == (1, None, [])
    events = [e["event"] for e in logged]
    assert "tier_base_url_invalid" in events and events[-1] == "channels_config_invalid"


def test_duplicate_channel_rejected():
    ns, logged = _load(_routes(channels=2, bases=["http://127.0.0.1:11536", "http://127.0.0.1:11536"]))
    assert ns["_channels_for_model"](HARRIER) == (1, None, [])
    assert "duplicates" in logged[-1]["error"]


# ---------------------------------------------------------------- picking

def test_pick_spreads_four_concurrent_requests_over_four_channels():
    ns, _ = _load(_routes())
    picks = [ns["_channel_pick"](BASES) for _ in range(4)]
    assert sorted(i for i, _ in picks) == [1, 2, 3, 4]
    assert ns["_channels_snapshot"]()["inflight"] == {b: 1 for b in BASES}
    for _, b in picks:
        ns["_channel_release"](b)
    assert ns["_channels_snapshot"]() == {"inflight": {}, "down": {}}


def test_pick_prefers_least_inflight_then_lowest_index():
    ns, _ = _load(_routes())
    i1, b1 = ns["_channel_pick"](BASES)
    assert (i1, b1) == (1, BASES[0])
    i2, _ = ns["_channel_pick"](BASES)
    assert i2 == 2
    ns["_channel_release"](b1)
    i3, _ = ns["_channel_pick"](BASES)
    assert i3 == 1  # channel 1 free again, ties broken by index


def test_down_channel_is_skipped_and_all_down_falls_back_to_channel_one():
    ns, logged = _load(_routes(), probe=lambda b: False)
    for b in BASES[1:]:
        ns["_channel_mark_down"](b, "transport")
    picks = [ns["_channel_pick"](BASES)[0] for _ in range(3)]
    assert picks == [1, 1, 1]
    ns["_channel_mark_down"](BASES[0], "transport")
    assert ns["_channel_pick"](BASES)[0] == 1  # never a dead embed path: primary always
    assert set(ns["_channels_snapshot"]()["down"]) == set(BASES)
    assert all(e["event"] == "channel_down" for e in logged)


def test_cooldown_expiry_probes_before_reuse_never_live_traffic():
    probed = []

    def probe(b):
        probed.append(b)
        return b == BASES[1]  # ch2 came back, ch3 still dead

    ns, logged = _load(_routes(), probe=probe)
    ns["_channel_mark_down"](BASES[1], "x")
    ns["_channel_mark_down"](BASES[2], "x")
    with ns["_channels_lock"]:
        ns["_channels_down_until"][BASES[1]] = time.monotonic() - 1  # cooldown ended
        ns["_channels_down_until"][BASES[2]] = time.monotonic() - 1
    picks = sorted(ns["_channel_pick"](BASES)[0] for _ in range(3))
    assert probed == [BASES[1], BASES[2]]
    assert picks == [1, 2, 4]  # ch3 re-marked down, ch2 back up
    events = [e["event"] for e in logged]
    assert events.count("channel_up") == 1 and events.count("channel_down") == 3


def test_config_check_probes_extra_channels_and_marks_dead_ones():
    ns, logged = _load(_routes(), probe=lambda b: b != BASES[3])
    ns["_channels_config_check"]()
    cfg = [e for e in logged if e["event"] == "channels_configured"]
    assert len(cfg) == 1 and cfg[0]["channels"] == 4 and cfg[0]["down"] == [BASES[3]]
    assert list(ns["_channels_snapshot"]()["down"]) == [BASES[3]]


def test_config_check_with_no_block_is_silent():
    ns, logged = _load({})
    ns["_channels_config_check"]()
    assert logged == []


def test_release_never_goes_negative():
    ns, _ = _load(_routes())
    ns["_channel_release"](BASES[0])
    assert ns["_channels_snapshot"]()["inflight"] == {}


# ---------------------------------------------------------------- source-level pins

def test_handler_picks_at_forward_releases_in_finally_and_stamps_events():
    src = _SRC.read_text(encoding="utf-8")
    start = src.index("def _handle_embeddings(")
    body = src[start:src.index("def _handle_embeddings(") + 40000]
    assert "_ch_n, _ch_kind, _ch_bases = _channels_for_model(model)" in body   # R2 O-2: (n, kind, bases)
    assert "_ch_idx, _ch_base = _channel_pick(_ch_bases)" in body
    assert 'req.full_url = f"{_ch_base}/api/embed"' in body
    assert "_channel_release(_ch_base)" in body
    assert body.count('"channel": _ch_idx, "channels": _ch_n') == 2  # embed + embed_fail
    # the pick happens inside the try that owns the WaitingRoom slot, before urlopen
    assert body.index("_channel_pick(_ch_bases)") < body.index("urllib.request.urlopen(req, timeout=60)")
    assert body.index("_channel_pick(_ch_bases)") > body.index("_WAITING_ROOM.admit(model, priority")


def test_reload_runs_config_check_outside_lock_and_pressure_exposes_channels():
    src = _SRC.read_text(encoding="utf-8")
    start = src.index("def reload_config(")
    body = src[start:src.index("def _gpu_blocked(")]
    assert "_channels_config_check()" in body
    assert body.index("_channels_config_check()") > body.index('"event": "config_loaded"')
    assert '"channels": (globals().get("_channels_snapshot") or (lambda: None))()' in src
    # channels shipped in 2.29; a later bump must not fail this test (HELM-237 bumped to 2.30)
    major, minor = (Path(_SRC).parent / "VERSION").read_text().strip().split(".")[:2]
    assert (int(major), int(minor)) >= (2, 29)


# ---------------------------------------------------------------- R2 S-10: /models presentation

def test_models_rows_show_slots_and_processes():
    """/models rows carry channels / channel_kind / channel_inflight / channel_urls; the
    pressure snapshot carries the same per-model view (brief 2.5, post-deploy check 2)."""
    bolt = "hf.co/unsloth/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF:UD-Q8_K_XL"
    routes = {"channels": {"default": 1, "models": {HARRIER: {"channels": 4, "base_urls": list(BASES)}}},
              "tiers": {"LOCAL_TINY": {"provider": "ollama", "model": bolt,
                                       "base_url": "http://127.0.0.1:11535", "backend": "tiny"},
                        "LOCAL_MID": {"provider": "ollama", "model": "qwen3:8b"},
                        "CLOUD": {"provider": "openrouter", "model": "x/y"}}}
    ns, logged = _load(routes)
    # The view helpers are not in _load's wanted set (the snapshot equality tests above must
    # stay exact), so extract them here.
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    extra = {"_channels_model_view", "_models_rows_with_channels", "_channels_scope_cap"}
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in extra]
    assert {n.name for n in keep} == extra
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(_SRC), "exec"), ns)

    class _Room:
        cap = 4
        def snapshot(self):
            return {"inflight": {bolt + "@tiny": 2, "qwen3:8b": 1}}
    ns["_WAITING_ROOM"] = _Room()
    ns["_thermal_backend_limits_for"] = lambda zone, backends, flag: {b: (6, 6) for b in backends}
    ns["_channels_inflight"][BASES[0]] = 3
    ns["_channels_inflight"][BASES[1]] = 1

    rows = [{"name": HARRIER}, {"name": bolt}, {"name": "qwen3:8b"}, {"name": "not-served:1b"}]
    out = {r["name"]: r for r in ns["_models_rows_with_channels"](rows)}
    h = out[HARRIER]
    assert (h["channels"], h["channel_kind"], h["channel_inflight"]) == (4, "processes", 4)
    assert h["channel_urls"] == BASES
    b = out[bolt]                      # no entry: today's tiny pool cap, a slots view
    assert (b["channels"], b["channel_kind"], b["channel_inflight"], b["channel_urls"]) == (6, "slots", 2, None)
    q = out["qwen3:8b"]                # main instance: WAITING_ROOM_CAP
    assert (q["channels"], q["channel_kind"], q["channel_inflight"]) == (4, "slots", 1)
    n = out["not-served:1b"]           # nothing serves it
    assert (n["channels"], n["channel_kind"], n["channel_inflight"], n["channel_urls"]) == (1, None, 0, None)
    assert all(r["channels"] >= 1 for r in rows)
    # An explicit slots entry shows its own count; the pressure snapshot carries the model view.
    routes["channels"]["models"][bolt] = {"kind": "slots", "channels": 4}
    v = ns["_channels_model_view"]()
    assert v[bolt]["channels"] == 4 and v[bolt]["by_backend"] == {"tiny": 4}
    assert v[HARRIER]["down"] == []
    assert logged == []
