"""HELM-307 tests (v2.33, 20261030): residency reconciler + per-model keep-alive.

One test per fix and per failure path. Same safety pattern as test_helm292_memfit_swap_gate.py:
the proxy is never imported; the functions are AST-extracted and exec'd in an isolated
namespace with fake fetch/post/run, no network, no config reads.

Run:  python3 -m pytest /srv/helm/tests/test_helm307_residency.py -q
"""
import ast
import collections
import json
import os
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "helm-proxy-v2.py"
_WANTED_FUNCS = {
    "_residency_conf", "_residency_flag", "_residency_parse_map", "_residency_instances",
    "_residency_idle_budget_s", "_residency_classify", "_residency_pinned_by_env",
    "_residency_parse_apps", "_residency_plan", "_residency_notify", "_residency_tick",
    "_residency_status", "_residency_keep_alive", "_residency_thread_alive",
    "_residency_loop_once", "_residency_loop", "_residency_start",
    # reused helpers
    "_memfit_conf", "_memfit_is_protected", "_memfit_protected_models", "_memfit_loaded",
    "_memfit_ollama_url", "_memfit_fetch_json", "_memfit_unload", "_memfit_resident_users",
    "_memfit_inflight", "_isolation_model_key", "_channels_keep_alive", "_h73_capture_nvidia_smi",
    "_memrelief_instances",
}
_WANTED_CONSTS = {"_RESIDENCY_DEFAULTS", "_RESIDENCY_LOCK", "_RESIDENCY_STATE", "_RESIDENCY_THREAD",
                  "_RESIDENCY_THREAD_LOCK", "_MEMFIT_DEFAULTS", "_MEMFIT_LOCK", "_MEMFIT_STATE",
                  "_MEMRELIEF_LOCK", "_MEMRELIEF_STATE",
                  "_RESIDENCY_CFG_FAULT_LOCK", "_RESIDENCY_CFG_FAULT_LAST", "_RESIDENCY_CFG_FAULT_INTERVAL_S"}  # HELM-308 (a)

GB = 1024 ** 3
BOLT = "hf.co/unsloth/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF:UD-Q8_K_XL"
HEAVY = "huihui_ai/Qwen3.6-abliterated:35b"
QWEN_EMB = "qwen3-embedding:0.6b-q8_0"
NOMIC = "nomic-embed-text:latest"
TINY = "huihui-e2b-16k:latest"
HARRIER = "hf.co/mradermacher/harrier-oss-v1-0.6b-GGUF:Q8_0"
POOL_EMBED = "http://127.0.0.1:11536"
POOL_TINY = "http://127.0.0.1:11535"
MAIN = "http://127.0.0.1:11434"
FAR = "2318-01-01T00:00:00.000000000Z"

SMI_HEAD = "pid, process_name, used_gpu_memory [MiB]\n"


def _load(events):
    tree = ast.parse(_SRC.read_text())
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in _WANTED_FUNCS)
            or (isinstance(n, ast.Assign) and {t.id for t in n.targets if isinstance(t, ast.Name)} & _WANTED_CONSTS)]
    got = {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    assert not (_WANTED_FUNCS - got), f"missing in {_SRC}: {sorted(_WANTED_FUNCS - got)}"
    mod = ast.Module(body=keep, type_ignores=[])
    ast.fix_missing_locations(mod)

    class _Room:
        inflight = {}

        def snapshot(self):
            return {"inflight": dict(self.inflight)}

    ns = {
        "__name__": "helm307_test_ns",
        "os": os, "time": time, "threading": threading, "json": json, "subprocess": subprocess,
        "urllib": urllib, "datetime": datetime, "timezone": timezone, "_collections": collections,
        "_conf": {"OLLAMA_HOST": "127.0.0.1", "OLLAMA_PORT": "11434"},
        "_routes": {
            "residency": {"tier1_always_warm": [{"name": QWEN_EMB}],
                          "on_demand_keep_alive": {"default": "10m", "models": {BOLT: "15m"}}},
            "channels": {"models": {HARRIER: {"keep_alive": "30m"}}},
            "tiers": {"LOCAL_TINY": {"base_url": POOL_TINY}},
        },
        "log_line": lambda ev: events.append(dict(ev)),
        "_conf_bad_value": lambda key, val, default, exc: default,
        "_WAITING_ROOM": _Room(),
        "_embed_pool_base": lambda: (POOL_EMBED, "embed"),
        "_channels_for_model": lambda m: (1, []),
        "_tier_ollama_base": lambda spec: (spec.get("base_url"), "tiny"),
        "_tg_send_presi": lambda text: True,
    }
    exec(compile(mod, str(_SRC), "exec"), ns)
    ns["_MEMFIT_STATE"]["model_use"] = {}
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


class _Box:
    """Fake instances {base: [(name, size, expires_at)]} + nvidia-smi text; records every POST."""

    def __init__(self, resident, smi=SMI_HEAD):
        self.resident = {b: list(v) for b, v in resident.items()}
        self.smi = smi
        self.posts, self.runs = [], []

    def fetch(self, url):
        base = url[:-len("/api/ps")]
        return {"models": [{"name": n, "size": s, "expires_at": e} for n, s, e in self.resident.get(base, [])]}

    def post(self, url, body):
        self.posts.append((url, json.loads(body)))
        return True

    def run(self, cmd, **kw):
        self.runs.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=self.smi, stderr="")


def _use(ns, key, last_mono):
    ns["_MEMFIT_STATE"]["model_use"][key] = {"last_mono": last_mono, "best_prio": 5, "best_mono": last_mono}


def _res(events, name):
    return [e for e in events if e["event"] == name]


def _tick(ns, box, now, **kw):
    return ns["_residency_tick"](now, fetch=box.fetch, post=box.post, run=box.run, **kw)


def test_classify_protected_and_tiny_never_unload(ns):
    c, prot = ns["_residency_classify"], {"qwen3-embedding:0.6b-q8_0"}
    assert c(QWEN_EMB, "embed", prot, 0, 864000.0, 1800.0) == ("always_warm", "keep", "protected")
    assert c(NOMIC, "embed", prot, 0, 864000.0, 1800.0)[:2] == ("on_demand", "unload")   # roster, not name
    assert c("huihui-e2b-16k", "tiny", prot, 0, 864000.0, 600.0) == ("tiny_lane", "keep", "layer tiny")


def test_classify_on_demand_past_budget_unloads(ns):
    c, bolt_key = ns["_residency_classify"], BOLT.lower()
    assert ns["_residency_idle_budget_s"](bolt_key, "ollama") == 900.0   # override beats the layer's 600
    assert c(BOLT, "ollama", set(), 0, 901.0, 900.0)[:2] == ("on_demand", "unload")
    assert c(BOLT, "ollama", set(), 0, 899.0, 900.0)[:2] == ("on_demand", "keep")
    assert c(BOLT, "ollama", set(), 2, 99999.0, 900.0)[:2] == ("in_flight", "keep")
    assert ns["_residency_idle_budget_s"]("x", "unknown-layer") is None
    assert c("x", "unknown-layer", set(), 0, 99999.0, None)[:2] == ("on_demand", "keep")   # no budget


def test_plan_first_seen_ages_pinned_by_env(ns):
    loaded = [((POOL_EMBED, "embed"), [{"name": HARRIER, "size": GB, "expires_at": FAR}])]
    rows, _f, _ok = ns["_residency_plan"](loaded, SMI_HEAD, set(), 1000.0)   # HELM never forwarded to it
    assert rows[0]["action"] == "keep" and rows[0]["pinned_by_env"] is True and rows[0]["idle_s"] == 0
    rows, _f, _ok = ns["_residency_plan"](loaded, SMI_HEAD, set(), 2801.0)    # 1801 s later > embed 1800
    assert rows[0]["cls"] == "on_demand" and rows[0]["action"] == "unload"


def test_plan_caps_unloads_largest_first(ns):
    loaded = [((None, "ollama"), [{"name": f"m{i}", "size": s * GB} for i, s in enumerate((3, 9, 5))])]
    for i in range(3):
        _use(ns, f"m{i}", 0.0)
    rows, _f, _ok = ns["_residency_plan"](loaded, SMI_HEAD, set(), 5000.0)   # all idle 5000 s > 600; cap 2
    by = {r["model"]: r for r in rows}
    assert by["m1"]["action"] == "unload" and by["m2"]["action"] == "unload"
    assert by["m0"]["action"] == "keep" and by["m0"]["reason"] == "tick cap"


def test_tick_dry_run_logs_and_counts_without_post(ns):
    box = _Box({MAIN: [(HEAVY, 22 * GB, None)]})
    _use(ns, HEAVY, 0.0)
    assert _tick(ns, box, 5000.0) == "dry_run"
    st = ns["_RESIDENCY_STATE"]
    assert st["would_unload_total"] == 1 and st["unloads_total"] == 0 and box.posts == []
    ev = _res(ns["_events"], "residency_would_unload")
    assert len(ev) == 1 and ev[0]["error_id"] == "HELM-RESIDENCY-UNLOAD"


def test_tick_enforce_posts_name_on_instance(ns, monkeypatch):
    monkeypatch.setenv("HELM_RESIDENCY_ENFORCE", "true")
    box = _Box({MAIN: [], POOL_EMBED: [(HARRIER, GB, FAR)]})
    first = _tick(ns, box, 1000.0)   # stamps first_seen
    assert first == "noop" and box.posts == []
    assert _tick(ns, box, 2801.0) == "unloaded"
    assert box.posts == [(f"{POOL_EMBED}/api/generate", {"model": HARRIER, "keep_alive": 0})]
    assert ns["_RESIDENCY_STATE"]["unloads_total"] == 1
    box.resident[POOL_EMBED] = [(HARRIER, GB, FAR)]
    ns["_MEMRELIEF_STATE"]["hold"] = True   # hold => no unload (tick-entry check; the pre-unload re-check is the same guard, untested race)
    n = len(box.posts)
    ns["_RESIDENCY_STATE"]["first_seen"].clear()
    _tick(ns, box, 9000.0)
    assert len(box.posts) == n
    assert _res(ns["_events"], "residency_unload")[0]["accepted"] is True


def test_tick_skips_while_relief_holds_or_recent(ns):
    box = _Box({MAIN: [(HEAVY, 22 * GB, None)]})
    ns["_MEMRELIEF_STATE"]["hold"] = True
    assert _tick(ns, box, 5000.0) == "skipped_relief"
    ns["_MEMRELIEF_STATE"]["hold"] = False
    ns["_MEMRELIEF_STATE"]["last_action_mono"] = 4970.0   # 30 s ago < grace 60
    assert _tick(ns, box, 5000.0) == "skipped_relief"
    assert ns["_RESIDENCY_STATE"]["skipped_relief_total"] == 2 and box.runs == [] and box.posts == []


def test_foreign_gpu_reported_never_killed(ns):
    ns["_conf"]["HELM_RESIDENCY_KNOWN_GPU_PROCS"] = "llama-server,ollama,/opt/example-index/,/opt/example-stt/"   # deployment value (HELM-408)
    smi = SMI_HEAD + "111, /opt/example-index/.venv/bin/python, 2800 MiB\n222, /opt/x/bin/py, 900 MiB\n"
    box = _Box({MAIN: []}, smi=smi)
    _tick(ns, box, 100.0)
    _tick(ns, box, 160.0)   # same pid again: not re-reported
    st = ns["_RESIDENCY_STATE"]
    assert list(st["foreign_pids"]) == ["222"] and st["foreign_gpu_total"] == 1
    ev = _res(ns["_events"], "residency_foreign_gpu")
    assert len(ev) == 1 and ev[0]["error_id"] == "HELM-RESIDENCY-FOREIGN-GPU"
    assert box.runs and box.runs[0][0] == "nvidia-smi" and box.posts == []
    box2 = _Box({MAIN: []}, smi="rc=9: nvidia-smi failed")   # failure path: counted + logged, tick survives
    assert _tick(ns, box2, 220.0) == "noop"
    assert st["smi_errors_total"] == 1 and _res(ns["_events"], "residency_fault")


def test_keep_alive_main_default_and_override_not_on_pools(ns):
    ka = ns["_residency_keep_alive"]
    assert ka(BOLT, None) == "15m" and ka(HEAVY, None) == "10m"
    assert ka(HEAVY, "http://127.0.0.1:11535") is None          # pools keep their own semantics
    assert ka(HARRIER, None) == "30m"                           # channel spec wins, unchanged
    ns["_routes"]["residency"]["on_demand_keep_alive"] = ["bad"]   # failure path: logged, Ollama default applies
    assert ka(HEAVY, None) is None and _res(ns["_events"], "residency_config_invalid")


# ---------------------------------------------- R2 O-4 (I10, N-2): lounge compatibility ----

def _with_waiting(ns, fn):
    """The real _residency_waiting_n (R2 O-4) over a fake lounge registry count."""
    tree = ast.parse(_SRC.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_residency_waiting_n")
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(_SRC), "exec"), ns)  # noqa: S102
    ns["_lounge_waiting_for"] = fn


def test_reconciler_keeps_model_with_waiting_passengers(ns):
    c = ns["_residency_classify"]
    assert c(HEAVY, "ollama", set(), 0, 99999.0, 600.0, waiting_n=2) == ("waiting", "keep", "passengers 2")
    assert c(HEAVY, "ollama", {HEAVY}, 0, 99999.0, 600.0, waiting_n=2)[0] == "always_warm"   # protected first
    assert c(HEAVY, "tiny", set(), 0, 99999.0, 600.0, waiting_n=2)[0] == "tiny_lane"
    assert c(HEAVY, "ollama", set(), 0, 99999.0, 600.0)[:2] == ("on_demand", "unload")             # default = today
    hk = ns["_isolation_model_key"](HEAVY)
    _with_waiting(ns, lambda key: 3 if key == hk else 0)
    _use(ns, hk, 0.0)
    loaded = [((None, "ollama"), [{"name": HEAVY, "size": 22 * GB}, {"name": "idle-x", "size": GB}])]
    _use(ns, "idle-x", 0.0)
    rows, _f, _ok = ns["_residency_plan"](loaded, SMI_HEAD, set(), 5000.0)
    by = {r["model"]: r for r in rows}
    assert (by[HEAVY]["cls"], by[HEAVY]["action"], by[HEAVY]["reason"]) == ("waiting", "keep", "passengers 3")
    assert by["idle-x"]["action"] == "unload"                                # nobody waits for it


def test_reconciler_waiting_read_error_keeps(ns):
    def boom(key):
        raise RuntimeError("registry torn")
    _with_waiting(ns, boom)
    _use(ns, ns["_isolation_model_key"](HEAVY), 0.0)
    loaded = [((None, "ollama"), [{"name": HEAVY, "size": 22 * GB}])]
    for t in (5000.0, 5100.0):
        rows, _f, _ok = ns["_residency_plan"](loaded, SMI_HEAD, set(), t)
        assert (rows[0]["action"], rows[0]["reason"]) == ("keep", "passengers 1")   # never unload on a guess
    assert ns["_RESIDENCY_STATE"]["waiting_read_errors_total"] == 2
    assert len([e for e in ns["_events"] if e.get("where") == "lounge_waiting"]) == 1   # logged once
