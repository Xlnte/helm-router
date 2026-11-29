"""HELM-292 tests (v2.31, 20261029): memory OOM set.

  fix 1  memfit: KV-aware need, reserve 10, swap_low / psi_high / relief_hold / layer_budget
         gates, pool layers gated, 503 body carries gate + measured values
  fix 2  Harrier finite keep_alive from channels.models[...].keep_alive
  3a     memstat telemetry: meminfo ext, PSI, zram, GPU-held remainder
  3b     automatic relief: danger line, sustain, candidates, hold/release hysteresis

Same safety pattern as the other suites: the proxy is never imported; the functions are
AST-extracted and exec'd in an isolated namespace with no network and no config reads.

Run:  python3 -m pytest /srv/helm/tests/test_helm292_memfit_swap_gate.py -q
"""
import ast
import collections
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_WANTED_FUNCS = {
    # memfit (HELM-229 + HELM-292)
    "_memfit_conf", "_memfit_enabled", "_memfit_prio_num", "_memfit_protected_models",
    "_memfit_is_protected", "_memfit_mem_available_bytes", "_memfit_ollama_url",
    "_memfit_fetch_json", "_memfit_post_json", "_memfit_loaded", "_memfit_sizes", "_memfit_note_use",
    "_memfit_resident_users", "_memfit_inflight", "_memfit_decide", "_memfit_unload",
    "_memfit_defer_body", "_memfit_headers", "_memfit_record", "_memfit_admit", "_memfit_status",
    "_memfit_pending_drop", "_memfit_parse_map", "_memfit_layer_for", "_memfit_kv_per_token",
    "_memfit_kv_estimate", "_memfit_kv_lookup", "_isolation_model_key",
    "_is_embedder_model",   # HELM-293: memory-roster embedders are never gated
    # memstat (3a)
    "_parse_meminfo_ext", "_parse_psi_memory", "_parse_zram_mm_stat", "_memstat_compute",
    "_memstat_read", "_memstat_latest", "_memstat_status",
    # relief (3b)
    "_memrelief_conf", "_memrelief_enabled", "_memrelief_hold_active", "_memrelief_danger",
    "_memrelief_hard_reason", "_memrelief_danger_reason",   # HELM-306
    "_memrelief_recovered", "_memrelief_instances", "_memrelief_candidates", "_memrelief_notify",
    "_memrelief_tick", "_memrelief_sample_fields", "_memrelief_status",
    # v2.32 FIX-NOW (review FN-1 / FN-2)
    "_memrelief_recover_reason", "_memrelief_release_locked", "_memrelief_thread_alive",
    "_memrelief_loop_once", "_memrelief_loop", "_memrelief_start",
    # fix 2
    "_channels_keep_alive",
}
_WANTED_CONSTS = {"_MEMFIT_ERROR", "_MEMFIT_DEFAULTS", "_MEMFIT_LOCK", "_MEMFIT_STATE",
                  "_MEMFIT_MODEL_USE_MAX", "_MEMSTAT_PSI_PATH", "_MEMSTAT_ZRAM_MM_STAT",
                  "_MEMSTAT_KEYS", "_MEMRELIEF_DEFAULTS", "_MEMRELIEF_LOCK", "_MEMRELIEF_STATE",
                  "_MEMRELIEF_THREAD", "_MEMRELIEF_THREAD_LOCK",
                  "_THERMAL_PROC_MEMINFO", "_THERMAL_STATE_LOCK"}

GB = 1024 ** 3
GEMMA = "gemma4-31b-it-ud-q4kxl-text"
HEAVY = "huihui_ai/Qwen3.6-abliterated:35b"
HARRIER = "hf.co/mradermacher/harrier-oss-v1-0.6b-GGUF:Q8_0"
QWEN_EMB = "qwen3-embedding:0.6b-q8_0"
TINY = "huihui-e2b-16k:latest"
MAIN = "http://127.0.0.1:11434"
POOL_EMBED = "http://127.0.0.1:11536"
CH2 = "http://127.0.0.1:11546"
POOL_TINY = "http://127.0.0.1:11535"

# A /proc/meminfo slice shaped like the live box (kB).
MEMINFO = """MemTotal:       127600748 kB
MemFree:        10983360 kB
MemAvailable:   38539312 kB
Buffers:          154508 kB
Cached:         65992280 kB
SwapTotal:      33554424 kB
SwapFree:        5728296 kB
AnonPages:      13001196 kB
Shmem:          21832696 kB
Slab:            3781000 kB
KernelStack:       61472 kB
PageTables:       324964 kB
SecPageTables:     73496 kB
"""
PSI = "some avg10=0.00 avg60=0.16 avg300=0.53 total=50271631\nfull avg10=0.00 avg60=0.16 avg300=0.53 total=49827561\n"
ZRAM = "16740265984 9180338220 9300049920        0 9436426240     5414   100754   979306  1005623\n"


def _ver(text: str) -> tuple:
    """HELM-343 3.4.3: VERSION is dotted (3.4.3); float() broke on the third component from 3.4.1 on."""
    return tuple(int(x) for x in text.strip().split("."))

def _load(events):
    tree = ast.parse(_SRC.read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _WANTED_FUNCS:
            keep.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == "_MemfitRefused":
            keep.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & _WANTED_CONSTS:
                keep.append(node)
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    assert not (_WANTED_FUNCS - got), f"missing in {_SRC}: {sorted(_WANTED_FUNCS - got)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)

    class _Room:
        inflight = {}

        def snapshot(self):
            return {"inflight": dict(self.inflight)}

    tg = []
    ns = {
        "__name__": "helm292_test_ns",
        "os": os, "time": time, "threading": threading, "json": json, "socket": socket,
        "urllib": urllib, "datetime": datetime, "timezone": timezone, "_collections": collections,
        "_conf": {"OLLAMA_HOST": "127.0.0.1", "OLLAMA_PORT": "11434", "HELM_EMBED_BASE_URL": POOL_EMBED},
        "_routes": {"residency": {"tier1_always_warm": [{"name": QWEN_EMB}]},
                    "channels": {"default": 1, "models": {HARRIER: {
                        "channels": 2, "base_urls": [POOL_EMBED, CH2], "keep_alive": "30m"}}}},
        "_priorities": {"_default": 6},
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": lambda key, val, default, exc: default,
        "_is_memory_critical_caller": lambda aid: "example-memory" in str(aid or "").lower(),
        "_WAITING_ROOM": _Room(),
        "_embed_pool_base": lambda: (POOL_EMBED, "embed"),
        "_channels_for_model": lambda m: (2, [POOL_EMBED, CH2]) if m == HARRIER else (1, []),
        "_tg_send_presi": lambda text: (tg.append(text) or True),
        "_tg": tg,
        "_THERMAL": {"memstat": None, "memstat_ts": None},
    }
    exec(compile(mod, str(_SRC), "exec"), ns)
    return ns


@pytest.fixture
def ns(monkeypatch):
    for k in list(os.environ):
        if k.startswith("HELM_"):
            monkeypatch.delenv(k, raising=False)
    events = []
    n = _load(events)
    n["_events"] = events
    return n


class _Ollama:
    """Fake instances: {base_url: {model: size}}; /api/tags shared; /api/show per model."""

    def __init__(self, resident, mem_available, shows=None):
        self.resident = {k: dict(v) for k, v in resident.items()}
        self.mem = mem_available
        self.shows = shows or {}
        self.unloads = []
        self.ps_calls = 0

    def _base(self, url):
        u = urllib.parse.urlsplit(url)
        return f"{u.scheme}://{u.netloc}"

    def fetch(self, url):
        if url.endswith("/api/ps"):
            self.ps_calls += 1
            return {"models": [{"name": n, "size": s} for n, s in self.resident.get(self._base(url), {}).items()]}
        if url.endswith("/api/tags"):
            return {"models": [{"name": GEMMA, "size": 17 * GB}, {"name": HEAVY, "size": 22 * GB},
                               {"name": HARRIER, "size": int(0.6 * GB)}, {"name": QWEN_EMB, "size": int(0.6 * GB)},
                               {"name": TINY, "size": 7 * GB}, {"name": "big:latest", "size": 48 * GB}]}
        raise AssertionError(url)

    def show(self, url, body):
        return self.shows.get(body["model"], {})

    def post(self, url, body):
        b = json.loads(body)
        self.unloads.append((self._base(url), b["model"]))
        self.resident.get(self._base(url), {}).pop(b["model"], None)
        return True

    def meminfo(self):
        return self.mem


def _memstat(swap_free=5.6, psi_some=0.0, psi_full=0.0, avail=36.0):
    return {"swap_free_gb": swap_free, "swap_total_gb": 32.0, "psi_some_avg10": psi_some,
            "psi_full_avg10": psi_full, "mem_available_gb": avail, "mem_total_gb": 121.7,
            "shmem_gb": 20.0, "gpu_held_gb": 25.0}


def _admit(ns, oll, model=GEMMA, agent="helm-bench-mail18-grader-gemma31", prio=5,
           base_url=None, backend=None, memstat=None):
    return ns["_memfit_admit"](model, agent, prio, base_url=base_url, backend=backend,
                               fetch=oll.fetch, post=oll.post, sleep=lambda s: None,
                               meminfo=oll.meminfo, memstat=memstat or _memstat(), show_post=oll.show)


def _defers(ns):
    return [e for e in ns["_events"] if e["event"] == "memfit_defer"]


# ================================================================== 3a telemetry
def test_meminfo_ext_psi_zram_parse_and_gpu_held_remainder(ns):
    mi = ns["_parse_meminfo_ext"](MEMINFO)
    assert mi["SwapFree"] == 5728296 * 1024 and mi["Shmem"] == 21832696 * 1024
    psi = ns["_parse_psi_memory"](PSI)
    assert psi == {"some_avg10": 0.0, "some_avg60": 0.16, "full_avg10": 0.0, "full_avg60": 0.16}
    assert ns["_parse_zram_mm_stat"](ZRAM) == 9300049920
    ms = ns["_memstat_compute"](mi, psi, 9300049920)
    assert ms["swap_free_gb"] == 5.46 and ms["shmem_gb"] == 20.82 and ms["psi_some_avg10"] == 0.0
    # remainder = Total - Free - Buffers - Cached - Anon - Slab - KernelStack - PageTables - SecPageTables - zram
    rem_kb = 127600748 - 10983360 - 154508 - 65992280 - 13001196 - 3781000 - 61472 - 324964 - 73496
    assert ms["gpu_held_gb"] == round((rem_kb * 1024 - 9300049920) / GB, 2)
    assert ms["file_cache_gb"] == round((154508 + 65992280 - 21832696) * 1024 / GB, 2)


def test_memstat_unreadable_sources_leave_fields_none_never_raise(ns, tmp_path):
    ns["_THERMAL_PROC_MEMINFO"] = str(tmp_path / "missing")
    ns["_MEMSTAT_PSI_PATH"] = str(tmp_path / "missing-psi")
    ns["_MEMSTAT_ZRAM_MM_STAT"] = str(tmp_path / "missing-zram")
    ms = ns["_memstat_read"]()
    assert ms["swap_free_gb"] is None and ms["gpu_held_gb"] is None and ms["psi_some_avg10"] is None
    # partial meminfo (the thermal suite's 3-line fixture): no gpu_held, no crash, no zram = 0
    ms = ns["_memstat_read"]("MemTotal: 131072000 kB\nMemFree: 1000 kB\nMemAvailable: 32768000 kB\n")
    assert ms["mem_total_gb"] == 125.0 and ms["gpu_held_gb"] is None and ms["zram_used_gb"] is None


def test_memstat_latest_respects_age(ns):
    ns["_THERMAL"]["memstat"], ns["_THERMAL"]["memstat_ts"] = _memstat(), time.monotonic()
    assert ns["_memstat_latest"]()["swap_free_gb"] == 5.6
    ns["_THERMAL"]["memstat_ts"] = time.monotonic() - 100
    assert ns["_memstat_latest"]() is None
    assert ns["_memstat_status"]()["age_s"] >= 99


# ================================================================== fix 1: KV estimate
def test_kv_per_token_from_show_geometry_and_hybrid_interval(ns):
    dense = {"model_info": {"general.architecture": "x", "x.block_count": 60,
                            "x.attention.head_count_kv": 8, "x.attention.key_length": 512,
                            "x.attention.value_length": 512}}
    assert ns["_memfit_kv_per_token"](dense) == 60 * 8 * 1024 * 2
    hybrid = {"model_info": {"general.architecture": "qwen35moe", "qwen35moe.block_count": 40,
                             "qwen35moe.attention.head_count_kv": 4, "qwen35moe.attention.key_length": 256,
                             "qwen35moe.attention.value_length": 256, "qwen35moe.full_attention_interval": 4}}
    assert ns["_memfit_kv_per_token"](hybrid) == int(40 * 4 * 512 * 2 / 4)
    # gemma4: head_count_kv is a per-layer array that /api/show omits -> not computable
    assert ns["_memfit_kv_per_token"]({"model_info": {"general.architecture": "gemma4",
                                                      "gemma4.block_count": 60,
                                                      "gemma4.attention.head_count_kv": None}}) is None
    assert ns["_memfit_kv_per_token"]({}) is None and ns["_memfit_kv_per_token"](None) is None
    # gemma-style sliding window (Bolt E4B: 42 layers, kv 2, k/v 512, swa 256, window 1024):
    # 7 global layers at full depth + 35 local layers at 1024 x 4 slots of 65536
    bolt = {"model_info": {"general.architecture": "gemma4", "gemma4.block_count": 42,
                           "gemma4.attention.head_count_kv": 2, "gemma4.attention.key_length": 512,
                           "gemma4.attention.value_length": 512, "gemma4.attention.key_length_swa": 256,
                           "gemma4.attention.value_length_swa": 256, "gemma4.attention.sliding_window": 1024}}
    exp = 7 * 2 * 1024 * 2 + 35 * 2 * 512 * 2 * (1024 * 4 / 65536)
    assert ns["_memfit_kv_per_token"](bolt) == int(exp)
    assert int(exp) * 65536 < 3 * GB   # ~2.1 GiB, not the 11 GiB a window-blind formula gives


def test_kv_estimate_geometry_vs_fallback_and_layer_ctx(ns):
    kv, src = ns["_memfit_kv_estimate"](17 * GB, "ollama", 100_000)
    assert src == "geometry" and kv == 100_000 * 65536
    kv, src = ns["_memfit_kv_estimate"](17 * GB, "ollama", None)      # fallback: min(60 %, 12 GiB)
    assert src == "fallback" and kv == int(17 * GB * 0.6)
    kv, _ = ns["_memfit_kv_estimate"](48 * GB, "ollama", None)
    assert kv == 12 * GB
    kv, _ = ns["_memfit_kv_estimate"](int(0.6 * GB), "embed", 1000)   # embed layer ctx 8192
    assert kv == 1000 * 8192
    kv, _ = ns["_memfit_kv_estimate"](1 * GB, "ollama", 10 ** 9)      # HELM-294: capped at 4x the weights
    assert kv == 4 * GB
    kv, _ = ns["_memfit_kv_estimate"](int(0.6 * GB), "ollama", 30_000)   # small model, 65k ctx: 1.9 GiB > 1x, < 4x
    assert kv == 30_000 * 65536 and kv > int(0.6 * GB)
    kv, _ = ns["_memfit_kv_estimate"](40 * GB, "ollama", 1000, num_ctx=131072)   # tier ctx above the layer total
    assert kv == 1000 * 131072
    kv, src = ns["_memfit_kv_estimate"](40 * GB, "ollama", 1000, override_gb=1.5)
    assert (kv, src) == (int(1.5 * GB), "override")


def test_kv_override_map_is_applied_by_model_key(ns):
    ns["_conf"]["HELM_MEMFIT_KV_OVERRIDE_GB"] = f"{HEAVY.lower()}=1.5,{GEMMA}=2"
    oll = _Ollama({MAIN: {}}, mem_available=40_919_871_488)
    ok, _, _ = _admit(ns, oll, memstat=_memstat(swap_free=10.0, avail=38.1))
    ev = [e for e in ns["_events"] if e["event"] == "memfit_admit"][0]
    assert ok is True and ev["kv_source"] == "override" and ev["kv_bytes"] == 2 * GB


def test_parse_map_and_layer_label(ns):
    assert ns["_memfit_parse_map"]("HELM_MEMFIT_LAYER_BUDGET_GB") == {"tiny": 14.0, "embed": 20.0}
    ns["_conf"]["HELM_MEMFIT_CTX_TOTAL"] = "ollama=65536,tiny=bogus"
    assert ns["_memfit_parse_map"]("HELM_MEMFIT_CTX_TOTAL") == {"ollama": 65536.0}
    assert ns["_memfit_layer_for"](None) == "ollama"
    assert ns["_memfit_layer_for"](POOL_TINY, "tiny") == "tiny"
    assert ns["_memfit_layer_for"](CH2, "embed") == "embed"
    assert ns["_memfit_layer_for"](CH2) == "port11546"


# ================================================================== fix 1: the crash replayed
def test_crash_admission_20261029_154849_is_now_deferred(ns):
    """memfit_admit 19:48:49Z: gemma 17.5 GiB, MemAvailable 40.92 GB (38.1 GiB), swap 45 MiB free.
    Old need 28.09 GB (size x 1.15 + 6 GiB) -> admitted. New: KV fallback 10.5 GiB + reserve 10."""
    oll = _Ollama({MAIN: {}}, mem_available=40_919_871_488)
    ok, body, cold = _admit(ns, oll, memstat=_memstat(swap_free=0.04, psi_some=0.0, avail=38.1))
    assert ok is False and cold is False
    assert body["error"] == "HELM_MEMFIT_DEFER" and body["error_id"] == "HELM-MEMFIT-DEFER"
    assert body["gates"] == ["swap_low"] and body["gate"] == "swap_low"
    assert body["need_gb"] == round((int(17 * GB * 1.15) + int(17 * GB * 0.6) + 10 * GB) / GB, 1)
    assert body["kv_source"] == "fallback" and body["swap_free_gb"] == 0.04
    assert body["retry_after_ms"] == 60000 and ns["_memfit_headers"](body)["Retry-After"] == "60"
    ev = _defers(ns)[0]
    assert ev["error_id"] == "HELM-MEMFIT-DEFER" and ev["gate"] == "swap_low" and ev["layer"] == "ollama"
    assert ev["swap_free_gb"] == 0.04 and ev["kv_bytes"] == int(17 * GB * 0.6)
    assert ns["_memfit_status"]()["defer_by_gate"] == {"swap_low": 1}
    assert oll.unloads == []   # hard gates never evict


def test_kv_aware_need_alone_defers_the_crash_load_without_swap(ns):
    """Even with swap available, 38.1 GiB < 20.1 + 10.5 + 10 = 40.6 GiB."""
    oll = _Ollama({MAIN: {}}, mem_available=40_919_871_488)
    ok, body, _ = _admit(ns, oll, memstat=_memstat(swap_free=10.0, avail=38.1))
    assert ok is False and body["gates"] == ["no_fit"]


def test_fits_with_swap_and_room_admits_cold_and_logs_new_fields(ns):
    oll = _Ollama({MAIN: {}}, mem_available=60 * GB)
    ok, body, cold = _admit(ns, oll, memstat=_memstat(swap_free=5.0, avail=60.0))
    assert (ok, body, cold) == (True, None, True)
    ev = [e for e in ns["_events"] if e["event"] == "memfit_admit"][0]
    assert ev["kv_source"] == "fallback" and ev["swap_free_gb"] == 5.0 and ev["layer"] == "ollama"
    assert ev["psi_some_avg10"] == 0.0


def test_swap_low_needs_both_conditions(ns):
    # swap gone but 20 GiB of headroom after the load -> no swap gate
    oll = _Ollama({MAIN: {}}, mem_available=70 * GB)
    ok, body, _ = _admit(ns, oll, memstat=_memstat(swap_free=0.1, avail=70.0))
    assert ok is True
    # 3 GiB of headroom with swap gone -> swap_low
    oll = _Ollama({MAIN: {}}, mem_available=int(43.6 * GB))
    ok, body, _ = _admit(ns, oll, memstat=_memstat(swap_free=0.1, avail=43.6))
    assert ok is False and body["gate"] == "swap_low"
    # same headroom with swap available -> admitted
    oll = _Ollama({MAIN: {}}, mem_available=int(43.6 * GB))
    ok, _, _ = _admit(ns, oll, memstat=_memstat(swap_free=4.0, avail=43.6))
    assert ok is True


def test_psi_high_defers_regardless_of_free_memory(ns):
    oll = _Ollama({MAIN: {}}, mem_available=90 * GB)
    ok, body, _ = _admit(ns, oll, memstat=_memstat(psi_some=25.0, avail=90.0))
    assert ok is False and body["gates"] == ["psi_high"] and body["psi_some_avg10"] == 25.0
    oll = _Ollama({MAIN: {}}, mem_available=90 * GB)
    ok, body, _ = _admit(ns, oll, memstat=_memstat(psi_full=6.0, avail=90.0))
    assert ok is False and body["gate"] == "psi_high"


def test_gates_report_when_memstat_is_unavailable_and_still_decide_on_fit(ns):
    oll = _Ollama({MAIN: {}}, mem_available=90 * GB)
    ok, _, cold = ns["_memfit_admit"](GEMMA, "x", 5, fetch=oll.fetch, post=oll.post, sleep=lambda s: None,
                                      meminfo=oll.meminfo, memstat=None, show_post=oll.show)
    # memstat None -> _memstat_latest() (THERMAL empty) -> _memstat_read() live; the gates
    # evaluate against the box, the fit test still runs: 90 GiB fits.
    assert ok is True and cold is True


def test_geometry_kv_is_used_when_show_is_readable_and_cached(ns):
    shows = {HEAVY: {"model_info": {"general.architecture": "q", "q.block_count": 40,
                                    "q.attention.head_count_kv": 4, "q.attention.key_length": 256,
                                    "q.attention.value_length": 256, "q.full_attention_interval": 4}}}
    oll = _Ollama({MAIN: {}}, mem_available=50 * GB, shows=shows)
    ok, _, _ = _admit(ns, oll, model=HEAVY, memstat=_memstat(avail=50.0))
    assert ok is True
    ev = [e for e in ns["_events"] if e["event"] == "memfit_admit"][0]
    assert ev["kv_source"] == "geometry" and ev["kv_bytes"] == int(40 * 4 * 512 * 2 / 4) * 65536
    calls = []
    assert ns["_memfit_kv_lookup"](lambda u, b: calls.append(b) or {}, HEAVY) == int(40 * 4 * 512 * 2 / 4)
    assert calls == []   # cached


def test_show_error_falls_back_and_logs(ns):
    def show(url, body):
        raise OSError("show down")
    oll = _Ollama({MAIN: {}}, mem_available=60 * GB)
    ok, _, _ = ns["_memfit_admit"](GEMMA, "x", 5, fetch=oll.fetch, post=oll.post, sleep=lambda s: None,
                                   meminfo=oll.meminfo, memstat=_memstat(avail=60.0), show_post=show)
    assert ok is True
    assert [e for e in ns["_events"] if e["event"] == "memfit_show_error"]
    assert [e for e in ns["_events"] if e["event"] == "memfit_admit"][0]["kv_source"] == "fallback"


# ================================================================== fix 1: pool layers
def test_resident_pool_model_is_never_gated(ns):
    oll = _Ollama({POOL_TINY: {TINY: 7 * GB}}, mem_available=1 * GB)
    ok, body, cold = _admit(ns, oll, model="huihui-e2b-16k", base_url=POOL_TINY, backend="tiny",
                            memstat=_memstat(swap_free=0.0, psi_some=99.0, avail=1.0))
    assert (ok, body, cold) == (True, None, False)
    assert ns["_memfit_status"]()["admits_resident_total"] == 1


def test_main_layer_has_no_budget_by_default_so_eviction_still_manages_it(ns):
    # 48 GiB cold load with an idle 22 GiB resident on main: evict path, not a budget refusal
    oll = _Ollama({MAIN: {HEAVY: 22 * GB}}, mem_available=70 * GB)
    oll_after = 92 * GB
    orig = oll.post

    def post(url, body):
        oll.mem = oll_after
        return orig(url, body)
    ns["_memfit_note_use"](HEAVY, 6, now=time.monotonic() - 600)
    ok, body, cold = ns["_memfit_admit"]("big:latest", "x", 5, fetch=oll.fetch, post=post, sleep=lambda s: None,
                                         meminfo=oll.meminfo, memstat=_memstat(avail=70.0), show_post=oll.show)
    assert (ok, body, cold) == (True, None, True) and oll.unloads == [(MAIN, ns["_isolation_model_key"](HEAVY))]


def test_cold_pool_load_is_gated_by_layer_budget_and_never_evicts(ns):
    # embed layer budget 20 GiB: qwen3 + harrier resident (2.7 each) + a 48 GiB cold load -> layer_budget
    oll = _Ollama({POOL_EMBED: {QWEN_EMB: int(2.7 * GB), HARRIER: int(2.7 * GB)}}, mem_available=90 * GB)
    ok, body, _ = _admit(ns, oll, model="big:latest", base_url=POOL_EMBED, backend="embed",
                         memstat=_memstat(avail=90.0))
    assert ok is False and body["gate"] == "layer_budget" and body["layer"] == "embed"
    assert body["layer_budget_gb"] == 20.0 and body["layer_resident_gb"] == 5.4
    assert oll.unloads == []
    # a cold Harrier on channel 2 with memory: admitted cold
    oll = _Ollama({CH2: {}}, mem_available=40 * GB)
    ok, _, cold = _admit(ns, oll, model=HARRIER, agent="example-jobs-embed", prio=4, base_url=CH2,
                         backend="embed", memstat=_memstat(avail=40.0))
    assert ok is True and cold is True
    # a cold Harrier when the box cannot take it: deferred with no_fit, nothing evicted on a pool
    oll = _Ollama({CH2: {}}, mem_available=5 * GB)
    ok, body, _ = _admit(ns, oll, model=HARRIER, agent="example-jobs-embed", prio=4, base_url=CH2,
                         backend="embed", memstat=_memstat(avail=5.0))
    assert ok is False and body["gate"] == "no_fit" and oll.unloads == []


def test_pool_gate_kill_switch_and_memory_critical_bypass(ns):
    ns["_conf"]["HELM_MEMFIT_POOL_GATE_ENABLED"] = "false"
    oll = _Ollama({CH2: {}}, mem_available=1 * GB)
    assert _admit(ns, oll, model=HARRIER, base_url=CH2, backend="embed") == (True, None, False)
    assert oll.ps_calls == 0
    ns["_conf"]["HELM_MEMFIT_POOL_GATE_ENABLED"] = "true"
    oll = _Ollama({MAIN: {}}, mem_available=1 * GB)
    assert _admit(ns, oll, agent="example-memory-core-search", memstat=_memstat(swap_free=0.0, psi_some=99.0)) == (True, None, False)


def test_ps_cache_is_per_instance(ns):
    oll = _Ollama({MAIN: {GEMMA: 17 * GB}, CH2: {}}, mem_available=90 * GB)
    assert ns["_memfit_loaded"](oll.fetch) and ns["_memfit_loaded"](oll.fetch, CH2) == []
    assert oll.ps_calls == 2


# ================================================================== relief hold gate
def test_relief_hold_defers_large_cold_loads_only(ns):
    with ns["_MEMRELIEF_LOCK"]:
        ns["_MEMRELIEF_STATE"]["hold"] = True
    oll = _Ollama({MAIN: {}}, mem_available=90 * GB)
    ok, body, _ = _admit(ns, oll, memstat=_memstat(avail=90.0))
    assert ok is False and body["gate"] == "relief_hold"
    oll = _Ollama({CH2: {}}, mem_available=90 * GB)
    ok, _, _ = _admit(ns, oll, model=HARRIER, base_url=CH2, backend="embed", memstat=_memstat(avail=90.0))
    assert ok is True   # 0.6 GiB < RELIEF_LARGE_GB


# ================================================================== 3b relief
def test_danger_and_recovery_lines(ns):
    d = ns["_memrelief_danger"]
    assert d(_memstat(swap_free=0.5, psi_some=12.0)) is True
    assert d(_memstat(swap_free=0.5, psi_some=1.0, avail=5.0)) is True
    assert d(_memstat(swap_free=0.5, psi_some=1.0, avail=30.0)) is False
    # HELM-306 (v3.2): swap alone no longer vetoes - MemAvailable under the hard floor is danger even with swap free
    assert d(_memstat(swap_free=5.0, psi_some=50.0, avail=1.0)) is True
    assert d(_memstat(swap_free=5.0, psi_some=50.0, avail=30.0)) is False  # the v2.31 rule: PSI some alone, swap free, plenty of RAM
    assert d({}) is None and d(None) is None
    r = ns["_memrelief_recovered"]
    assert r(_memstat(swap_free=3.5, psi_some=1.0, avail=10.0)) is True
    assert r(_memstat(swap_free=3.5, psi_some=7.0, avail=10.0)) is False
    assert r(_memstat(swap_free=2.0, psi_some=0.0, avail=10.0)) is False


def test_candidates_largest_then_longest_idle_never_protected_inflight_or_tiny(ns):
    now = float(round(time.monotonic()))   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    ns["_memfit_note_use"](HEAVY, 5, now=now - 600)
    ns["_memfit_note_use"]("big", 5, now=now - 100)
    ns["_memfit_note_use"](GEMMA, 5, now=now - 5)          # recently used -> skipped
    ns["_WAITING_ROOM"].inflight["hf.co/x@embed"] = 1
    loaded = [
        ((None, "ollama"), [{"name": HEAVY, "size": 22 * GB}, {"name": "big:latest", "size": 48 * GB},
                            {"name": GEMMA, "size": 17 * GB}]),
        ((POOL_EMBED, "embed"), [{"name": QWEN_EMB, "size": int(2.7 * GB)}, {"name": HARRIER, "size": int(2.7 * GB)}]),
        ((CH2, "embed"), [{"name": "hf.co/x", "size": 3 * GB}]),
        ((POOL_TINY, "tiny"), [{"name": TINY, "size": 7 * GB}]),
        ((CH2 + "x", "embed"), None),
    ]
    c = ns["_memrelief_candidates"](loaded, ns["_memfit_protected_models"](), now)
    keys = [(x[0], x[2]) for x in c]
    assert keys == [(None, "big"), (None, ns["_isolation_model_key"](HEAVY)), (POOL_EMBED, ns["_isolation_model_key"](HARRIER))]
    assert c[0][3] == 48 * GB and c[1][4] == 600.0
    # size tie: longest idle first
    loaded = [((None, "ollama"), [{"name": "a", "size": 1 * GB}, {"name": "b", "size": 1 * GB}])]
    ns["_memfit_note_use"]("a", 5, now=now - 50)
    ns["_memfit_note_use"]("b", 5, now=now - 500)
    assert [x[2] for x in ns["_memrelief_candidates"](loaded, set(), now)] == ["b", "a"]


def _tick(ns, oll, memstat, now):
    return ns["_memrelief_tick"](memstat, now, fetch=oll.fetch, post=oll.post)


def test_relief_fires_after_sustain_unloads_largest_holds_then_releases(ns):
    t0 = float(round(time.monotonic()))   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    oll = _Ollama({MAIN: {HEAVY: 22 * GB, GEMMA: 17 * GB}, POOL_EMBED: {QWEN_EMB: int(2.7 * GB)},
                   CH2: {HARRIER: int(2.7 * GB)}, POOL_TINY: {TINY: 7 * GB}}, mem_available=5 * GB)
    ns["_memfit_note_use"](HEAVY, 5, now=t0 - 600)
    ns["_memfit_note_use"](GEMMA, 5, now=t0 - 600)
    danger = _memstat(swap_free=0.2, psi_some=30.0, avail=5.0)
    assert _tick(ns, oll, _memstat(), t0) == "ok"
    assert _tick(ns, oll, danger, t0 + 1) == "watching"
    assert _tick(ns, oll, danger, t0 + 10) == "watching"
    assert ns["_memrelief_status"]()["state"] == "watching"
    assert _tick(ns, oll, danger, t0 + 21) == "unloaded"
    assert oll.unloads == [(MAIN, ns["_isolation_model_key"](HEAVY))]
    st = ns["_memrelief_status"]()
    assert st["state"] == "hold" and st["unloads_total"] == 1 and st["episodes_total"] == 1
    assert st["last_action"]["swap_free_gb"] == 0.2 and st["last_action"]["psi_some_avg10"] == 30.0
    assert ns["_memrelief_hold_active"]() is True
    kinds = [e["event"] for e in ns["_events"]]
    assert kinds.index("memrelief_hold_enter") < kinds.index("memrelief_unload")
    ev = [e for e in ns["_events"] if e["event"] == "memrelief_unload"][0]
    assert ev["error_id"] == "HELM-MEMRELIEF-UNLOAD" and ev["model"] == ns["_isolation_model_key"](HEAVY)
    assert ev["size_bytes"] == 22 * GB and ev["mem_available_gb"] == 5.0
    assert ns["_tg"] == []   # Telegram FYI off by default
    # cooldown: no second action for 30 s
    assert _tick(ns, oll, danger, t0 + 25) == "cooldown"
    assert _tick(ns, oll, danger, t0 + 52) == "unloaded"
    assert oll.unloads[1] == (MAIN, GEMMA)
    # next: only Harrier is left (qwen3 protected, tiny never)
    assert _tick(ns, oll, danger, t0 + 83) == "unloaded"
    assert oll.unloads[2] == (CH2, ns["_isolation_model_key"](HARRIER))
    assert _tick(ns, oll, danger, t0 + 114) == "no_candidate"
    assert QWEN_EMB in oll.resident[POOL_EMBED] and TINY in oll.resident[POOL_TINY]
    # danger clears but not yet recovered (swap 2 GiB): hold stays
    # (v2.32: MemAvailable kept under EXIT_MEMAVAIL_GB 16 so this exercises the swap exit path)
    assert _tick(ns, oll, _memstat(swap_free=2.0, psi_some=0.0, avail=10.0), t0 + 150) == "hold"
    assert _tick(ns, oll, _memstat(swap_free=4.0, psi_some=0.0, avail=10.0), t0 + 160) == "hold"
    assert _tick(ns, oll, _memstat(swap_free=4.0, psi_some=0.0, avail=10.0), t0 + 219) == "hold"
    assert _tick(ns, oll, _memstat(swap_free=4.0, psi_some=0.0, avail=10.0), t0 + 221) == "released"
    assert ns["_memrelief_hold_active"]() is False
    assert ns["_memrelief_status"]()["state"] == "armed"
    assert [e["event"] for e in ns["_events"]].count("memrelief_hold_exit") == 1


def test_relief_episode_cap_disabled_and_telegram_opt_in(ns):
    t0 = float(round(time.monotonic()))   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    oll = _Ollama({MAIN: {"a": 1 * GB, "b": 1 * GB, "c": 1 * GB}}, mem_available=1 * GB)
    ns["_conf"]["HELM_MEMRELIEF_MAX_PER_EPISODE"] = "2"
    ns["_conf"]["HELM_MEMRELIEF_TELEGRAM"] = "true"
    danger = _memstat(swap_free=0.0, psi_some=50.0, avail=1.0)
    _tick(ns, oll, danger, t0)
    assert _tick(ns, oll, danger, t0 + 21) == "unloaded"
    assert len(ns["_tg"]) == 1 and "unloaded a" in ns["_tg"][0]
    assert _tick(ns, oll, danger, t0 + 52) == "unloaded"
    assert _tick(ns, oll, danger, t0 + 83) == "exhausted"
    assert len(oll.unloads) == 2
    ns["_conf"]["HELM_MEMRELIEF_ENABLED"] = "false"
    # HELM-302: the episode left a hold active; the first disabled tick clears it
    assert _tick(ns, oll, danger, t0 + 120) == "hold_cleared_disabled"
    assert _tick(ns, oll, danger, t0 + 121) == "disabled"
    assert ns["_memrelief_status"]()["enabled"] is False


def test_relief_fault_is_counted_logged_and_sampler_survives(ns):
    t0 = float(round(time.monotonic()))   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    danger = _memstat(swap_free=0.0, psi_some=50.0, avail=1.0)

    def fetch(url):
        raise OSError("ps down")
    ns["_memrelief_tick"](danger, t0, fetch=fetch)
    out = ns["_memrelief_tick"](danger, t0 + 21, fetch=fetch)
    # /api/ps unreachable on every instance -> loaded None everywhere -> no candidate, no fault
    assert out == "no_candidate"
    ns["_memfit_loaded"] = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    assert ns["_memrelief_tick"](danger, t0 + 60, fetch=fetch) == "fault"
    st = ns["_memrelief_status"]()
    assert st["faults_total"] == 1 and "boom" in st["last_fault"]["error"]
    assert [e for e in ns["_events"] if e["event"] == "memrelief_fault"][-1]["error_id"] == "HELM-MEMRELIEF-FAULT"


def test_relief_status_shape_for_rationale(ns):
    st = ns["_memrelief_status"]()
    assert st["state"] == "armed" and st["danger_now"] is None and st["enabled"] is True
    assert st["thresholds"]["swap_floor_gb"] == 1.0 and st["thresholds"]["exit_sustain_s"] == 60.0
    assert st["telegram"] is False and any("tiny pool" in s for s in st["never_unloaded"])
    assert st["recent"] == [] and st["last_action"] is None


def test_relief_instances_exclude_tiny(ns):
    inst = ns["_memrelief_instances"]()
    assert inst == [(None, "ollama"), (POOL_EMBED, "embed"), (CH2, "embed")]


# ================================================================== fix 2
def test_channels_keep_alive_from_routes(ns):
    assert ns["_channels_keep_alive"](HARRIER) == "30m"
    assert ns["_channels_keep_alive"](QWEN_EMB) is None
    ns["_routes"]["channels"]["models"][HARRIER]["keep_alive"] = 1800
    assert ns["_channels_keep_alive"](HARRIER) == 1800
    ns["_routes"]["channels"]["models"][HARRIER]["keep_alive"] = True
    assert ns["_channels_keep_alive"](HARRIER) is None
    assert [e for e in ns["_events"] if e["event"] == "channels_config_invalid"]


def test_shipped_routes_give_harrier_a_finite_keep_alive():
    import yaml
    routes = yaml.safe_load((_SRC.parent / "config" / "helm-routes.yaml.example").read_text())
    spec = routes["channels"]["models"][HARRIER]
    assert spec["keep_alive"] == "30m"
    # qwen3-embedding stays pinned by the warm-pin script
    pin = (_SRC.parent / "deploy" / "bin" / "helm-warm-pin.sh").read_text()
    assert "qwen3-embedding:0.6b-q8_0" in pin and '"keep_alive":-1' in pin


# ================================================================== wiring (source-level)
def test_source_wiring_dispatch_embed_rationale_pressure_and_chart():
    src = _SRC.read_text()
    # dispatch gates pool tiers too (no `if not _tier_base` guard any more)
    assert 'globals().get("_memfit_admit") if not _tier_base' not in src
    assert "base_url=_tier_base, backend=_tier_backend," in src
    # embed handler gates the chosen channel/pool instance and never counts a memfit 503 as an Ollama outcome
    assert "base_url=(_ch_base or _embed_base)" in src
    assert "if not _mf_refused:   # HELM-292" in src
    assert "_reply_with_meta(503, ollama_resp, _memfit_headers(ollama_resp))" in src
    # keep_alive injection for channelled models
    assert '_ch_ka = globals().get("_channels_keep_alive")' in src
    # sampler tick records memstat and drives relief
    assert "_THERMAL[\"memstat\"] = memstat" in src
    # v2.32 (FN-2): relief is NOT driven by the sampler tick any more; main() starts its own thread
    assert '_relief_tick = globals().get("_memrelief_tick")' not in src
    assert src.count("    _memrelief_start()\n") == 1
    # /v1/pressure and /rationale publish the new blocks
    assert '"memstat": (globals().get("_memstat_status")' in src
    assert src.count('"memrelief": (globals().get("_memrelief_status")') == 2
    # /thermal-history points carry the four series + totals
    assert '"swap_free_gb": r.get("swap_free_gb"), "psi_some_avg10": r.get("psi_some_avg10")' in src
    assert '"swap_total_gb": (_THERMAL.get("memstat") or {}).get("swap_total_gb")' in src
    # defaults
    assert '"HELM_MEMFIT_RESERVE_GB": 10.0' in src
    # chart + collector
    page = (_SRC.parent / "status" / "index.html").read_text()
    assert page.count("#ff2bd6") >= 3 and "seg('swap',py" in page and "tcGpuHeld" in page
    col = (_SRC.parent / "scripts" / "thermal_collector.py").read_text()
    assert 'p.get("memstat")' in col and "min(sw) if sw else None" in col
    assert _ver((_SRC.parent / "VERSION").read_text()) >= (3, 2)   # 3.3 = HELM-322


# ================================================================== v2.32 FIX-NOW (review)
def _enter_hold(ns, oll, t0):
    """Drive one danger episode to the first unload; returns the tick time of the action."""
    danger = _memstat(swap_free=0.2, psi_some=30.0, avail=5.0)
    assert _tick(ns, oll, danger, t0) == "watching"
    assert _tick(ns, oll, danger, t0 + 21) == "unloaded"
    assert ns["_memrelief_hold_active"]() is True
    return t0 + 21


def _hold_oll():
    return _Ollama({MAIN: {HEAVY: 22 * GB}}, mem_available=5 * GB)


def test_fn1_recover_reason_paths(ns):
    rr = ns["_memrelief_recover_reason"]
    assert rr(_memstat(swap_free=3.5, psi_some=1.0, avail=10.0)) == "swap"
    assert rr(_memstat(swap_free=0.5, psi_some=0.0, avail=40.0)) == "memavail"
    assert rr(_memstat(swap_free=0.5, psi_some=0.0, avail=15.9)) is None     # under 16 GiB
    assert rr(_memstat(swap_free=0.5, psi_some=6.0, avail=40.0)) is None     # PSI not low
    assert rr(_memstat(swap_free=5.0, psi_some=6.0, avail=40.0)) is None     # PSI gates both paths
    ms = _memstat(swap_free=0.5, psi_some=0.0, avail=40.0)
    ms["psi_some_avg10"] = None
    assert rr(ms) is None            # memavail path needs a readable PSI ("low" is unknowable)
    ms["swap_free_gb"] = 4.0
    assert rr(ms) == "swap"          # v2.31 rule kept: unreadable PSI does not block the swap path
    # tunable + hot (helm.conf value read per call, as /reload swaps _conf)
    ns["_conf"]["HELM_MEMRELIEF_EXIT_MEMAVAIL_GB"] = "50"
    assert rr(_memstat(swap_free=0.5, psi_some=0.0, avail=40.0)) is None
    assert ns["_memrelief_status"]()["thresholds"]["exit_memavail_gb"] == 50.0


def test_fn1_sticky_swap_releases_on_memavail_after_exit_sustain(ns):
    """The review's scenario: swap stays 0.5 GiB, PSI 0, MemAvailable 40 GiB for 60 s -> released."""
    oll = _hold_oll()
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    calm = _memstat(swap_free=0.5, psi_some=0.0, avail=40.0)
    assert _tick(ns, oll, calm, t + 10) == "hold"          # recovering starts
    assert _tick(ns, oll, calm, t + 69) == "hold"          # 59 s < EXIT_SUSTAIN_S 60
    assert _tick(ns, oll, calm, t + 70) == "released"
    st = ns["_memrelief_status"]()
    assert st["state"] == "armed" and ns["_memrelief_hold_active"]() is False
    assert st["releases_by_reason"] == {"swap": 0, "memavail": 1, "max_hold": 0, "disabled": 0}
    assert st["last_release"]["reason"] == "memavail" and st["last_release"]["swap_free_gb"] == 0.5
    ex = [e for e in ns["_events"] if e["event"] == "memrelief_hold_exit"]
    assert len(ex) == 1 and ex[0]["reason"] == "memavail"


def test_fn1_swap_path_release_is_counted_by_reason(ns):
    oll = _hold_oll()
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    calm = _memstat(swap_free=4.0, psi_some=0.0, avail=10.0)
    assert _tick(ns, oll, calm, t + 1) == "hold"
    assert _tick(ns, oll, calm, t + 61) == "released"
    assert ns["_memrelief_status"]()["releases_by_reason"]["swap"] == 1


def test_fn1_max_hold_releases_logged_counted_and_rearms(ns):
    """Neither exit line is ever met (swap 0.5, MemAvailable 12): the hold ends after HOLD_MAX_S
    of calm (FN-A: the clock starts on the first calm tick, t+100)."""
    oll = _hold_oll()
    t0 = float(round(time.monotonic()))  # whole seconds: exact float arithmetic at the HOLD_MAX_S boundary
    t = _enter_hold(ns, oll, t0)                           # hold_since = t
    stuck = _memstat(swap_free=0.5, psi_some=0.0, avail=12.0)
    assert _tick(ns, oll, stuck, t + 100) == "hold"        # calm_since = t+100
    assert _tick(ns, oll, stuck, t + 900) == "hold"        # hold age 900, calm only 800
    assert _tick(ns, oll, stuck, t + 999) == "hold"
    assert _tick(ns, oll, stuck, t + 1000) == "hold_timeout"
    st = ns["_memrelief_status"]()
    assert st["state"] == "armed" and st["hold_timeouts_total"] == 1 and st["calm_for_s"] is None
    assert st["releases_by_reason"]["max_hold"] == 1 and st["last_release"]["held_s"] == 1000.0
    ev = [e for e in ns["_events"] if e["event"] == "memrelief_hold_timeout"]
    assert len(ev) == 1 and ev[0]["error_id"] == "HELM-MEMRELIEF-HOLD-TIMEOUT"
    assert ev[0]["held_s"] == 1000.0 and ev[0]["calm_s"] == 900.0
    assert ev[0]["hold_max_s"] == 900.0 and ev[0]["swap_free_gb"] == 0.5
    # memfit no longer sees the hold
    assert ns["_memrelief_hold_active"]() is False
    # a NEW danger episode re-arms the hold (sustain again, then act)
    ns["_memfit_note_use"](HEAVY, 5, now=t - 600)
    oll.resident[MAIN][HEAVY] = 22 * GB
    danger = _memstat(swap_free=0.2, psi_some=30.0, avail=5.0)
    assert _tick(ns, oll, danger, t + 1001) == "watching"
    assert _tick(ns, oll, danger, t + 1022) == "unloaded"
    assert ns["_memrelief_hold_active"]() is True and ns["_memrelief_status"]()["episodes_total"] == 2


def test_fn1_max_hold_never_releases_during_danger_and_is_tunable(ns):
    oll = _hold_oll()
    ns["_conf"]["HELM_MEMRELIEF_HOLD_MAX_S"] = "120"
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    danger = _memstat(swap_free=0.2, psi_some=30.0, avail=5.0)
    # still in danger past HOLD_MAX_S: the hold is doing its job, it stays
    assert _tick(ns, oll, danger, t + 200) in ("unloaded", "no_candidate", "cooldown")
    assert ns["_memrelief_hold_active"]() is True
    stuck = _memstat(swap_free=0.5, psi_some=0.0, avail=12.0)
    # FN-A: hold age 201 s >= 120 s, but calm only starts now: no release on the first calm tick
    assert _tick(ns, oll, stuck, t + 201) == "hold"
    assert _tick(ns, oll, stuck, t + 201 + 119) == "hold"
    assert _tick(ns, oll, stuck, t + 201 + 120) == "hold_timeout"
    # 0 disables the bound (rollback knob)
    ns["_conf"]["HELM_MEMRELIEF_HOLD_MAX_S"] = "0"
    t2 = _enter_hold(ns, _Ollama({MAIN: {GEMMA: 17 * GB}}, mem_available=5 * GB), t + 1000)
    assert _tick(ns, oll, stuck, t2 + 5000) == "hold"
    assert ns["_memrelief_status"]()["thresholds"]["hold_max_s"] == 0.0


def test_fn2_loop_once_runs_without_thermal_sample_uses_direct_read(ns, tmp_path):
    """Flag independence: with no sampler memstat (HELM_THERMAL_SAMPLE_EVENT_ENABLED=false
    never writes one) relief still reads /proc itself and ticks."""
    (tmp_path / "meminfo").write_text(MEMINFO)
    (tmp_path / "psi").write_text(PSI)
    ns["_THERMAL_PROC_MEMINFO"] = str(tmp_path / "meminfo")
    ns["_MEMSTAT_PSI_PATH"] = str(tmp_path / "psi")
    ns["_MEMSTAT_ZRAM_MM_STAT"] = str(tmp_path / "nozram")
    assert ns["_THERMAL"]["memstat"] is None
    seen = []
    real = ns["_memrelief_tick"]
    ns["_memrelief_tick"] = lambda ms, now=None, **k: (seen.append(ms) or real(ms, now, **k))
    assert ns["_memrelief_loop_once"](time.monotonic()) == "ok"
    assert seen and seen[0]["swap_free_gb"] == round(5728296 / 1024 ** 2, 2)
    st = ns["_memrelief_status"]()["loop"]
    assert st["ticks_total"] == 1 and st["last_result"] == "ok" and st["last_tick_age_s"] is not None
    assert st["last_tick_at"] and st["errors_total"] == 0 and st["last_error"] is None
    # a fresh sampler sample is reused instead of re-reading /proc
    fresh = _memstat(swap_free=9.0, psi_some=0.0, avail=50.0)
    with ns["_THERMAL_STATE_LOCK"]:
        ns["_THERMAL"]["memstat"], ns["_THERMAL"]["memstat_ts"] = fresh, time.monotonic()
    ns["_memrelief_loop_once"]()
    assert seen[-1]["swap_free_gb"] == 9.0
    # disabled: no /proc read (the tick gets no sample), result "disabled"
    ns["_conf"]["HELM_MEMRELIEF_ENABLED"] = "false"
    n = len(seen)
    assert ns["_memrelief_loop_once"]() == "disabled" and len(seen) == n + 1 and seen[-1] is None


def test_fn2_loop_errors_are_logged_counted_and_visible(ns):
    ns["_memstat_latest"] = lambda **k: (_ for _ in ()).throw(RuntimeError("proc gone"))
    assert ns["_memrelief_loop_once"]() == "loop_error"
    st = ns["_memrelief_status"]()["loop"]
    assert st["errors_total"] == 1 and "proc gone" in st["last_error"]["error"]
    assert st["last_error"]["where"] == "loop" and st["last_result"] == "loop_error"
    ev = [e for e in ns["_events"] if e["event"] == "memrelief_loop_error"]
    assert ev and ev[0]["error_id"] == "HELM-MEMRELIEF-LOOP" and "RuntimeError" in ev[0]["error"]


def test_fn2_tick_fault_surfaces_as_loop_last_error(ns):
    danger = _memstat(swap_free=0.0, psi_some=50.0, avail=1.0)
    ns["_memstat_latest"] = lambda **k: danger
    t0 = float(round(time.monotonic()))   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    ns["_memrelief_loop_once"](t0)
    ns["_memfit_loaded"] = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ps boom"))
    assert ns["_memrelief_loop_once"](t0 + 21) == "fault"
    st = ns["_memrelief_status"]()
    assert st["faults_total"] == 1 and st["loop"]["last_error"]["where"] == "tick"
    assert "ps boom" in st["loop"]["last_error"]["error"] and st["loop"]["errors_total"] == 0


def test_fn2_loop_survives_and_honours_stop_and_interval(ns):
    calls, sleeps = [], []
    stop = threading.Event()
    ns["_memrelief_loop_once"] = lambda now=None: (calls.append(1), "ok")[1]
    ns["_conf"]["HELM_MEMRELIEF_INTERVAL_S"] = "0.5"

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 3:
            stop.set()
    ns["_memrelief_loop"](stop_event=stop, sleep=sleep)
    assert len(calls) == 3 and sleeps == [0.5, 0.5, 0.5]
    ns["_conf"]["HELM_MEMRELIEF_INTERVAL_S"] = "0.01"     # floored at 0.2 s
    stop.clear(); sleeps.clear()
    ns["_memrelief_loop"](stop_event=stop, sleep=sleep)
    assert sleeps == [0.2, 0.2, 0.2]


def test_fn2_thread_start_is_idempotent_and_alive_is_reported(ns):
    release = threading.Event()
    started = []

    def target():
        started.append(1)
        release.wait(5)
    assert ns["_memrelief_status"]()["loop"]["alive"] is False
    assert ns["_memrelief_start"](target=target) is True
    assert ns["_memrelief_start"](target=target) is False      # live thread reused
    assert ns["_memrelief_status"]()["loop"]["alive"] is True
    assert ns["_MEMRELIEF_THREAD"].name == "helm-memrelief" and ns["_MEMRELIEF_THREAD"].daemon
    release.set()
    ns["_MEMRELIEF_THREAD"].join(2)
    assert ns["_memrelief_status"]()["loop"]["alive"] is False
    assert ns["_memrelief_start"](target=lambda: None) is True  # dead thread is replaced
    ns["_MEMRELIEF_THREAD"].join(2)
    assert len(started) == 1
    assert [e["event"] for e in ns["_events"]].count("memrelief_thread_start") == 2


def test_fn2_sampler_tick_source_has_no_relief_call():
    tree = ast.parse(_SRC.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_thermal_sample_tick")
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | \
            {n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert not any("memrelief" in x for x in names)
    loop = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_thermal_sampler_loop")
    assert not any("memrelief" in getattr(n, "id", "") for n in ast.walk(loop))


# ================================================================== HELM-302
def test_helm302_disabling_relief_mid_hold_clears_hold_and_memfit_stops_refusing(ns):
    oll = _hold_oll()
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    big = _Ollama({MAIN: {}}, mem_available=90 * GB)
    ok, body, _ = _admit(ns, big, memstat=_memstat(avail=90.0))
    assert ok is False and body["gate"] == "relief_hold"
    ns["_conf"]["HELM_MEMRELIEF_ENABLED"] = "false"            # operator kill switch via /reload
    stuck = _memstat(swap_free=0.5, psi_some=0.0, avail=12.0)
    assert _tick(ns, oll, stuck, t + 5) == "hold_cleared_disabled"
    assert ns["_memrelief_hold_active"]() is False
    st = ns["_memrelief_status"]()
    assert st["releases_by_reason"]["disabled"] == 1 and st["last_release"]["reason"] == "disabled"
    ev = [e for e in ns["_events"] if e["event"] == "memrelief_hold_cleared_disabled"]
    assert len(ev) == 1 and ev[0]["error_id"] == "HELM-MEMRELIEF-HOLD-CLEARED-DISABLED"
    ok, body, _ = _admit(ns, big, memstat=_memstat(avail=90.0))
    assert ok is True, body                                    # memfit no longer refuses on the hold
    assert _tick(ns, oll, stuck, t + 6) == "disabled"           # cleared once, counted once
    assert ns["_memrelief_status"]()["releases_by_reason"]["disabled"] == 1


def test_helm302_relief_loop_clears_hold_when_disabled(ns):
    oll = _hold_oll()
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    ns["_conf"]["HELM_MEMRELIEF_ENABLED"] = "false"
    assert ns["_memrelief_loop_once"](t + 1) == "hold_cleared_disabled"
    assert ns["_memrelief_hold_active"]() is False



def test_fna_danger_reentry_restarts_the_calm_clock(ns):
    """review v2.32 FN-A: a danger tick mid-hold resets the max-hold calm clock."""
    oll = _hold_oll()
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    stuck = _memstat(swap_free=0.5, psi_some=0.0, avail=12.0)
    danger = _memstat(swap_free=0.2, psi_some=30.0, avail=5.0)
    assert _tick(ns, oll, stuck, t + 10) == "hold"          # calm clock starts
    assert ns["_memrelief_status"]()["calm_for_s"] is not None
    assert _tick(ns, oll, stuck, t + 800) == "hold"         # 790 s calm
    assert _tick(ns, oll, danger, t + 850) in ("no_candidate", "unloaded", "cooldown")
    assert ns["_memrelief_status"]()["calm_for_s"] is None  # danger cleared the clock
    assert _tick(ns, oll, stuck, t + 851) == "hold"         # calm restarts at t+851
    assert _tick(ns, oll, stuck, t + 1200) == "hold"        # hold age 1200, calm 349
    assert _tick(ns, oll, stuck, t + 851 + 899) == "hold"
    assert _tick(ns, oll, stuck, t + 851 + 900) == "hold_timeout"
    ev = [e for e in ns["_events"] if e["event"] == "memrelief_hold_timeout"][-1]
    assert ev["calm_s"] == 900.0 and ev["held_s"] == 1751.0


# ================================================================== R2 S-5 (HELM-303/304/305, review F-8/F-9)
def test_helm303_no_sample_during_hold_does_not_advance_calm_clock(ns):
    oll = _hold_oll()
    t = _enter_hold(ns, oll, float(round(time.monotonic())))
    calm = _memstat(swap_free=0.5, psi_some=0.0, avail=12.0)
    assert _tick(ns, oll, calm, t + 100) == "hold"                 # calm_since = t+100
    assert _tick(ns, oll, None, t + 105) == "no_sample"
    assert _tick(ns, oll, None, t + 110) == "no_sample"
    st = ns["_memrelief_status"]()
    assert st["no_sample_ticks_total"] == 2 and st["hold_no_sample_s"] == 10.0
    assert ns["_MEMRELIEF_STATE"]["calm_since"] == t + 100 + 10    # shifted by the blind time
    assert len([e for e in ns["_events"] if e["event"] == "memrelief_hold_no_sample"]) == 1   # once a minute


def test_helm304_start_restarts_a_dead_thread_and_watchdog_flags_it(ns):
    dead = threading.Thread(target=lambda: None)
    dead.start(); dead.join()
    ns["_MEMRELIEF_THREAD"] = dead
    assert ns["_memrelief_thread_alive"]() is False
    assert ns["_memrelief_start"](target=lambda: time.sleep(0.2)) is True       # what reload_config now does
    assert ns["_memrelief_thread_alive"]() is True
    # reload_config must end with the (seam-guarded) start call
    src = _SRC.read_text()
    assert '(globals().get("_memrelief_start") or (lambda: None))()' in src
    assert src.index('(globals().get("_memrelief_start")') > src.index("def reload_config")


def test_helm305_tick_age_measured_from_tick_end(ns, tmp_path):
    (tmp_path / "meminfo").write_text(MEMINFO)
    (tmp_path / "psi").write_text(PSI)
    ns["_THERMAL_PROC_MEMINFO"] = str(tmp_path / "meminfo")
    ns["_MEMSTAT_PSI_PATH"] = str(tmp_path / "psi")
    ns["_MEMSTAT_ZRAM_MM_STAT"] = str(tmp_path / "nozram")
    real = ns["_memrelief_tick"]
    ns["_memrelief_tick"] = lambda ms, now=None, **k: (time.sleep(0.3) or real(ms, now, **k))
    ns["_memrelief_loop_once"]()
    loop = ns["_memrelief_status"]()["loop"]
    assert loop["last_tick_duration_s"] >= 0.3
    assert loop["last_tick_age_s"] < 0.3          # was ~duration + age when measured from the start


def test_review_f8_half_filled_memstat_counts_gates_unavailable(ns):
    oll = _Ollama({MAIN: {}}, mem_available=60 * GB)
    half = _memstat()
    half["psi_full_avg10"] = None                 # one sample missing: the PSI gate cannot fire
    ok, body, cold = _admit(ns, oll, memstat=half)
    assert ok and cold
    st = ns["_memfit_status"]()
    assert st["gates_unavailable_total"] == 1 and st["last_decision"]["gates_unavailable"] is True


def test_review_f9_exhausted_logged_once_per_episode(ns):
    t0 = float(round(time.monotonic()))   # HELM-494: whole-second base, as HELM-430: with a fractional t0, (t0+21)-(t0+1) can be 19.999... < SUSTAIN_S
    oll = _Ollama({MAIN: {"a": 1 * GB, "b": 1 * GB}}, mem_available=1 * GB)
    ns["_conf"]["HELM_MEMRELIEF_MAX_PER_EPISODE"] = "1"
    danger = _memstat(swap_free=0.0, psi_some=50.0, avail=1.0)
    _tick(ns, oll, danger, t0)
    assert _tick(ns, oll, danger, t0 + 21) == "unloaded"
    assert _tick(ns, oll, danger, t0 + 52) == "exhausted"
    assert _tick(ns, oll, danger, t0 + 83) == "exhausted"
    assert len([e for e in ns["_events"] if e["event"] == "memrelief_exhausted"]) == 1
