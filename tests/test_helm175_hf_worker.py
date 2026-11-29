"""HELM-175: HF worker backend — HELM-side policy tests.

Same harness as test_helm114_isolation.py: the HF block + isolation/thermal
machinery is AST-extracted from helm-proxy-v2.py and exec'd in an isolated
namespace. The worker is a FAKE `opener` (no socket); the WaitingRoom is the
real class; every I/O entry point the refusal paths must not touch RAISES.

Properties pinned here (requirements §8 acceptance list, ADDENDUM §3):
  AT-3/AT-6  testing_only refused outside TESTING, admitted inside, refused
             again the call after deactivate (decided on the EFFECTIVE mode).
  AT-5       worker down => 503 BACKEND_UNAVAILABLE, shaped, never empty.
  E1/E2      isolation TESTING refuses non-exempt HF callers exactly like Ollama.
  RED        thermal RED refuses non-memory HF callers (429), admits memory roster.
  §7 log     one event per call with request_id/backend/logical_model/capability.
  /models    HF rows carry capability/backend/status/mode/memory_mb/revision.
  kill       HELM_HF_WORKER_ENABLED=false => 503 HF_DISABLED, worker never called.
  divert     _hf_is_worker_model is name-driven off the cached registry; unknown
             names are NOT HF (Ollama path unchanged).
Run: python3 -m pytest /srv/helm/tests/test_helm175_hf_worker.py -q
"""
import ast
import io
import json
import os
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helm114_isolation as _iso  # noqa: E402  (reuses its loader + safety layers)

_SRC = _iso._SRC

_HF_FUNCS = {
    "_hf_conf", "_hf_enabled", "_hf_url", "_hf_log_throttled", "_hf_call", "_hf_refresh_registry",
    "_hf_refresh_do", "_hf_refresh_fetch", "_hf_response_defect",
    "_hf_spec", "_hf_is_worker_model", "_hf_error_body", "_hf_testing_only_refusal",
    "_hf_thermal_refusal", "_hf_global_slot_hooks", "_hf_global_slot_wired", "_hf_run", "_hf_ident", "_hf_str_list",
    "_hf_handle_embed", "_hf_handle_rerank", "_hf_handle_classify", "_hf_models_rows",
    "_hf_worker_summary", "_isolation_known_gpu_tenants", "_isolation_known_tenant_match",
    "_priority_label", "_resolve_priority", "_priority_registration", "identify",
    "_is_embedder_model", "_defer_429_headers", "_pressure_headers", "_wr_wait_reset",
    "_wr_wait_record", "_wr_wait_fields",
}
_HF_CLASSES = set()
_HF_CONSTS = {
    "_HF_DEFAULTS", "_HF_BACKEND", "_HF_REG_LOCK", "_HF_REG", "_HF_LOG_THROTTLE", "_HF_LOG_THROTTLE_S",
    "_HF_ERROR_UNAVAILABLE", "_HF_ERROR_DISABLED", "_HF_ERROR_TESTING", "_HF_ERROR_UNKNOWN",
    "_HF_ERROR_CAPABILITY", "_HF_ERROR_TOO_MANY", "_HF_ERROR_BAD_REQUEST", "_HF_GLOBAL_SLOT",
    "_WR_WAIT_RECORD_FAULT_LOGGED", "_LANE_AGING_FLOOR", "_LANE_AGING_STEP_DEFAULT",
}

WORKER_STATUS = {
    "version": "0.1", "device": "cuda", "resident_mb": 1875, "resident_count": 1, "mem_available_mb": 60000,
    "models": {
        "harrier_06b": {"name": "harrier_06b", "capability": "EMBED", "mode": "prod_candidate",
                        "path": "/srv/models/embeddings/harrier-oss-v1-0.6b", "dims": 1024, "native_dims": 1024,
                        "mrl": False, "dtype": "bfloat16", "revision": "abc", "state": "loaded",
                        "memory_mb": 1875, "quantization": "none", "path_exists": True},
        "harrier_27b": {"name": "harrier_27b", "capability": "EMBED", "mode": "testing_only",
                        "path": "/srv/models/embeddings/harrier-oss-v1-27b", "dims": 5376, "native_dims": 5376,
                        "mrl": False, "dtype": "bfloat16", "revision": "def", "state": "unloaded",
                        "memory_mb": 0, "exact_search_only": True, "quantization": "none", "path_exists": True},
        "qwen_rerank_06b": {"name": "qwen_rerank_06b", "capability": "RERANK", "mode": "prod_candidate",
                            "path": "/srv/models/rerankers/qwen3-reranker-0.6b", "dtype": "bfloat16",
                            "revision": "ghi", "state": "unloaded", "memory_mb": 0, "quantization": "none",
                            "path_exists": True},
        "index_sufficiency_v8c1": {"name": "index_sufficiency_v8c1", "capability": "CLASSIFY",
                                   "mode": "prod_candidate", "path": "/x", "dtype": "float32",
                                   "revision": "jkl", "state": "unloaded", "memory_mb": 0,
                                   "quantization": "none", "path_exists": True},
    },
}


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeWorker:
    """Stands in for urllib.request.urlopen against the worker."""

    def __init__(self, status=WORKER_STATUS):
        self.status = status
        self.calls = []
        self.down = False
        self.embed_status = 200
        self.embed_body = None

    def __call__(self, req, timeout=None):
        self.calls.append((req.get_method(), req.full_url, json.loads(req.data) if req.data else None, timeout))
        if self.down:
            raise ConnectionRefusedError(111, "Connection refused")
        path = req.full_url.split("18815", 1)[1]
        if path == "/status":
            return _FakeResp(json.dumps(self.status).encode())
        body = json.loads(req.data)
        if path == "/embed":
            if self.embed_status != 200:
                raise urllib.error.HTTPError(req.full_url, self.embed_status, "err", {},
                                             io.BytesIO(json.dumps(self.embed_body).encode()))
            n = len(body["input"])
            d = body.get("dimensions") or 1024
            return _FakeResp(json.dumps({"model": body["model"], "embeddings": [[0.1] * d] * n, "dims": d,
                                         "count": n, "resident_mb": 1875, "load_ms": 0, "inference_ms": 3}).encode())
        if path == "/rerank":
            res = [{"index": i, "score": 1.0 - i * 0.1} for i in range(len(body["documents"]))]
            if body.get("top_n"):
                res = res[:body["top_n"]]
            return _FakeResp(json.dumps({"model": body["model"], "results": res, "scored": len(body["documents"]),
                                         "resident_mb": 1875, "load_ms": 0, "inference_ms": 4}).encode())
        if path == "/classify":
            n = len(body.get("pairs") or body.get("texts") or [])
            return _FakeResp(json.dumps({"model": body["model"], "num_labels": 1,
                                         "results": [{"index": i, "logit": 1.0, "prob": 0.73} for i in range(n)],
                                         "resident_mb": 1875, "load_ms": 0, "inference_ms": 2}).encode())
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b'{"error":{"code":"X","message":"nf"}}'))


class _Handler:
    """Minimal stand-in for the BaseHTTPRequestHandler surface the HF handlers use."""

    def __init__(self):
        self.replies = []

    def _reply(self, status, body):
        self.replies.append((status, body, {}))

    def _reply_with_meta(self, status, body, headers):
        if isinstance(body, dict) and isinstance(body.get("_meta"), dict):
            meta = body.pop("_meta")
            headers = {**headers, **(meta.get("headers") or {})}
        self.replies.append((status, body, headers))

    @property
    def last(self):
        return self.replies[-1]


@pytest.fixture
def ns(tmp_path, monkeypatch):
    saved = (set(_iso._WANTED_FUNCS), set(_iso._WANTED_CONSTS), set(_iso._thermal._WANTED_CLASSES))
    _iso._WANTED_FUNCS |= _HF_FUNCS
    _iso._WANTED_CONSTS |= _HF_CONSTS
    _iso._thermal._WANTED_CLASSES |= _HF_CLASSES
    try:
        ns = _iso._load(tmp_path, monkeypatch)
    finally:
        _iso._WANTED_FUNCS, _iso._WANTED_CONSTS, _iso._thermal._WANTED_CLASSES = saved
    # the HF path DOES touch the WaitingRoom and thermal — give it real/inert ones
    ns["_WAITING_ROOM"] = ns["WaitingRoom"](cap=4, admit_timeout=5.0)
    ns["_THERMAL_FIELDS"] = {"thermal_state": "GREEN", "thermal_max_c": 60.0}
    ns["_thermal_update"] = lambda now=None: dict(ns["_THERMAL_FIELDS"])
    ns["_live_track_start"] = lambda *a, **k: "rid"
    ns["_live_track_admitted"] = lambda rid: None
    ns["_live_track_done"] = lambda rid: None
    ns["_pressure_headers"] = lambda pstate=None: {}
    ns["_pressure_state"] = lambda: {"state": "GREEN", "retry_after_ms": 0}
    ns["_conf"]["HELM_DEFER_DEFAULT_RETRY_AFTER_MS"] = "1000"
    ns["uuid"] = __import__("uuid")
    worker = _FakeWorker()
    ns["_HF_WORKER"] = worker
    real_call = ns["_hf_call"]
    ns["_hf_call"] = lambda path, payload, timeout_s, opener=None: real_call(path, payload, timeout_s,
                                                                             opener=opener or worker)
    ns["_HF_REG"].update({"ts": 0.0, "models": {}, "ok": False, "error": None, "status": {}, "refreshing": False})
    return ns


def _ev(ns, name):
    return [e for e in ns["_events"] if e.get("event") == name]


def _embed(ns, model, agent_id="example-grader-embed", path="/v1/embeddings", **extra):
    h = _Handler()
    body = {"model": model, "input": ["a", "b"], "agent_id": agent_id, **extra}
    ident = ns["identify"](body, "embed")
    prio = ns["_resolve_priority"](agent_id, body.get("priority"))
    ns["_hf_handle_embed"](h, body, __import__("time").time(), path, model, ["a", "b"], agent_id, prio, ident, None)
    return h.last


# ------------------------------------------------------------------ registry / divert

def test_registry_refresh_and_divert_is_name_driven(ns):
    assert ns["_hf_is_worker_model"]("harrier_06b") is True
    assert ns["_hf_is_worker_model"]("nomic-embed-text") is False      # Ollama path untouched
    assert ns["_hf_is_worker_model"]("") is False and ns["_hf_is_worker_model"](None) is False
    assert ns["_HF_REG"]["ok"] and ns["_HF_REG"]["fetched"] == 1
    # cached within TTL: no second /status call
    ns["_hf_is_worker_model"]("qwen_rerank_06b")
    assert len([c for c in ns["_HF_WORKER"].calls if c[1].endswith("/status")]) == 1


def test_registry_failure_keeps_last_good_map_and_flags_unreachable(ns):
    ns["_hf_refresh_registry"](force=True)
    ns["_HF_WORKER"].down = True
    reg = ns["_hf_refresh_registry"](force=True)
    assert reg["ok"] is False and "unreachable" in reg["error"] and "harrier_06b" in reg["models"]
    assert _ev(ns, "hf_worker_unreachable")
    assert ns["_hf_worker_summary"]()["reachable"] is False


# --------------------------------------------------------------------- embed path

def test_embed_success_openai_shape_and_log_event(ns):
    status, body, _ = _embed(ns, "harrier_06b")
    assert status == 200 and body["object"] == "list" and len(body["data"]) == 2
    assert body["_helm"]["backend"] == "hf_worker" and body["_helm"]["request_id"]
    ev = _ev(ns, "embed")
    assert len(ev) == 1
    e = ev[0]
    assert e["backend"] == "hf_worker" and e["logical_model"] == "harrier_06b" and e["capability"] == "EMBED"
    assert e["request_id"] == body["_helm"]["request_id"] and e["success"] is True and e["error_code"] is None
    assert e["physical_model"] == "/srv/models/embeddings/harrier-oss-v1-0.6b" and e["model_revision"] == "abc"
    assert e["output_dimensions"] == 1024 and e["wr_admit"] == "clean" and e["agent_id"] == "example-grader-embed"
    # worker was told this is NOT a testing window
    call = [c for c in ns["_HF_WORKER"].calls if c[1].endswith("/embed")][-1]
    assert call[2]["allow_testing_only"] is False


def test_embed_ollama_shape_on_api_embed(ns):
    status, body, _ = _embed(ns, "harrier_06b", path="/api/embed")
    assert status == 200 and "embeddings" in body and body["_helm"]["backend"] == "hf_worker"


def test_embed_dimensions_forwarded(ns):
    status, body, _ = _embed(ns, "harrier_06b", dimensions=256)
    assert status == 200 and len(body["data"][0]["embedding"]) == 256
    call = [c for c in ns["_HF_WORKER"].calls if c[1].endswith("/embed")][-1]
    assert call[2]["dimensions"] == 256


def test_worker_down_is_503_backend_unavailable_shaped(ns):
    ns["_hf_refresh_registry"](force=True)
    ns["_HF_WORKER"].down = True
    status, body, _ = _embed(ns, "harrier_06b")
    assert status == 503 and body["error"]["code"] == "BACKEND_UNAVAILABLE" and body["backend"] == "hf_worker"
    ev = _ev(ns, "embed_fail")
    assert ev and ev[-1]["error_code"] == "BACKEND_UNAVAILABLE" and ev[-1]["stage"] == "worker"
    assert not any(ns["_WAITING_ROOM"].snapshot()["inflight"].values())   # slot released


def test_worker_error_body_passes_through_with_helm_fields(ns):
    ns["_HF_WORKER"].embed_status = 507
    ns["_HF_WORKER"].embed_body = {"error": {"type": "worker_error", "code": "INSUFFICIENT_MEMORY", "message": "no"}}
    status, body, _ = _embed(ns, "harrier_06b")
    assert status == 507 and body["error"]["code"] == "INSUFFICIENT_MEMORY" and body["request_id"]
    assert _ev(ns, "embed_fail")[-1]["error_code"] == "INSUFFICIENT_MEMORY"


def test_unknown_model_when_worker_never_reached(ns):
    ns["_HF_WORKER"].down = True
    h = _Handler()
    ns["_hf_handle_rerank"](h, {"model": "ghost", "query": "q", "documents": ["d"]}, 0.0, "/v1/rerank")
    st, body, _ = h.last
    assert st == 404 and body["error"]["code"] == "UNKNOWN_MODEL" and "unreachable" in body["error"]["message"]


def test_kill_switch_never_calls_worker(ns):
    ns["_hf_refresh_registry"](force=True)
    ns["_conf"]["HELM_HF_WORKER_ENABLED"] = "false"
    n_before = len(ns["_HF_WORKER"].calls)
    status, body, _ = _embed(ns, "harrier_06b")
    assert status == 503 and body["error"]["code"] == "HF_DISABLED"
    assert len(ns["_HF_WORKER"].calls) == n_before


def test_too_many_inputs_refused_before_admission(ns):
    h = _Handler()
    ns["_conf"]["HELM_HF_MAX_INPUTS"] = "1"
    ns["_hf_handle_embed"](h, {"model": "harrier_06b"}, 0.0, "/v1/embeddings", "harrier_06b", ["a", "b"],
                           "x", 6, {"agent_id": "x"}, None)
    assert h.last[0] == 400 and h.last[1]["error"]["code"] == "TOO_MANY_INPUTS"


# ------------------------------------------------------------ testing_only (AT-3/AT-6)

def test_testing_only_refused_in_traffic_admitted_in_testing_refused_after_deactivate(ns):
    status, body, _ = _embed(ns, "harrier_27b", agent_id="helm-bench")
    assert status == 403 and body["error"]["code"] == "MODEL_REQUIRES_TESTING_MODE"
    assert _ev(ns, "embed_fail")[-1]["stage"] == "testing_only"
    tok = _iso._activate(ns, "TESTING", ttl_s=600)
    status, body, _ = _embed(ns, "harrier_27b", agent_id="helm-bench")
    assert status == 200
    call = [c for c in ns["_HF_WORKER"].calls if c[1].endswith("/embed")][-1]
    assert call[2]["allow_testing_only"] is True
    st, _ = ns["_isolation_deactivate"](tok)
    assert st == 200
    status, body, _ = _embed(ns, "harrier_27b", agent_id="helm-bench")
    assert status == 403 and body["error"]["code"] == "MODEL_REQUIRES_TESTING_MODE"   # AT-6: not cached


def test_testing_only_refused_after_ttl_expiry(ns, monkeypatch):
    _iso._activate(ns, "TESTING", ttl_s=60)
    assert _embed(ns, "harrier_27b", agent_id="helm-bench")[0] == 200
    real = ns["time"].monotonic
    monkeypatch.setattr(ns["time"], "monotonic", lambda: real() + 61)
    assert _embed(ns, "harrier_27b", agent_id="helm-bench")[0] == 403


# ------------------------------------------------------------- isolation (E1/E2)

def test_isolation_testing_refuses_non_exempt_hf_caller_and_counts(ns):
    _iso._activate(ns, "TESTING", ttl_s=600)
    status, body, _ = _embed(ns, "harrier_06b", agent_id="example-grader-embed")
    assert status == 503 and body["error"] == ns["_ISOLATION_ERROR"] and body["backend"] == "hf_worker"
    assert ns["_ISOLATION"]["blocked_by_agent"] == {"example-grader-embed": 1}
    assert _ev(ns, "embed_fail")[-1]["stage"] == "isolation"
    # memory roster + harness admitted, same as the Ollama sites
    assert _embed(ns, "harrier_06b", agent_id="example-memory")[0] == 200
    assert _embed(ns, "harrier_06b", agent_id="helm-bench")[0] == 200
    assert ns["_ISOLATION"]["exempt_by_agent"] == {"example-memory": 1, "helm-bench": 1}


def test_isolation_off_refuses_everyone_including_memory(ns):
    _iso._activate(ns, "OFF", ttl_s=60)
    assert _embed(ns, "harrier_06b", agent_id="example-memory")[0] == 503


# ------------------------------------------------------------------- thermal RED

def _unwire_v2(ns):
    """On a tree that carries HELM-178 the harness extracts its slot hooks too; these
    tests pin the v1 fallback, so remove them from the exec namespace."""
    ns.pop("_thermal_slot_acquire", None)
    ns.pop("_thermal_slot_release", None)


@pytest.mark.skip(reason="HELM-195c (decision 20261005): the v1 RED 429 refusal in the HF path "
                         "(_hf_thermal_refusal call) is commented out in helm-proxy-v2.py — the "
                         "zone slot limit + queue order govern. Re-enable with that path.")
def test_thermal_red_defers_non_memory_admits_memory_roster(ns):
    _unwire_v2(ns)
    ns["_THERMAL_FIELDS"] = {"thermal_state": "RED", "thermal_max_c": 95.0}
    status, body, headers = _embed(ns, "harrier_06b", agent_id="example-grader-embed")
    assert status == 429 and body["error"] == ns["_THERMAL_DEFER_ERROR"] and body["reason"] == "helm_thermal_red"
    assert headers.get("Retry-After")
    assert _ev(ns, "embed_fail")[-1]["error_code"] == "THERMAL_RED"
    assert _embed(ns, "harrier_06b", agent_id="example-memory")[0] == 200


def test_v2_slot_hook_acquired_released_and_hold_is_503(ns):
    log = []

    def acq(agent_id, priority, timeout=None, backend="ollama"):
        log.append(("acquire", agent_id, backend))
        if agent_id == "held":
            return None, {"error": "THERMAL_HOLD", "thermal_state": "RED", "max_c": 95.0, "retry_after_ms": 12000}
        return "tok", None

    def rel(tok):
        log.append(("release", tok))

    ns["_HF_GLOBAL_SLOT"] = (acq, rel)
    assert ns["_hf_global_slot_wired"]() is True
    assert _embed(ns, "harrier_06b", agent_id="example-grader-embed")[0] == 200
    assert log == [("acquire", "example-grader-embed", "hf_worker"), ("release", "tok")]
    ns["_HF_WORKER"].down = True
    _embed(ns, "harrier_06b", agent_id="example-grader-embed")
    assert log[-1] == ("release", "tok")                       # released on failure too
    ns["_HF_WORKER"].down = False
    status, body, _ = _embed(ns, "harrier_06b", agent_id="held")
    assert status == 503 and body["error"] == "THERMAL_HOLD" and body["backend"] == "hf_worker"
    assert log[-2:] == [("acquire", "held", "hf_worker"), ("release", None)]
    assert _ev(ns, "embed_fail")[-1]["stage"] == "thermal_hold"
    assert not any(ns["_WAITING_ROOM"].snapshot()["inflight"].values())
    # with v2 wired the v1 pre-refusal is NOT applied (the gate owns RED)
    ns["_THERMAL_FIELDS"] = {"thermal_state": "RED", "thermal_max_c": 95.0}
    assert _embed(ns, "harrier_06b", agent_id="example-grader-embed")[0] == 200


def test_without_v2_hooks_v1_policy_applies_and_summary_says_unwired(ns):
    _unwire_v2(ns)
    assert ns["_hf_global_slot_wired"]() is False
    assert ns["_hf_worker_summary"]()["global_slot_wired"] is False


# --------------------------------------------------------------- rerank / classify

def test_rerank_shape_validation_and_log(ns):
    h = _Handler()
    ns["_hf_handle_rerank"](h, {"model": "qwen_rerank_06b", "query": "q", "documents": ["a", "b", "c"], "top_n": 2,
                                "return_documents": True, "agent_id": "example-memory-index"}, 0.0, "/v1/rerank")
    st, body, _ = h.last
    assert st == 200 and body["object"] == "list" and [r["index"] for r in body["results"]] == [0, 1]
    assert body["results"][0]["document"] == "a" and body["_helm"]["backend"] == "hf_worker"
    e = _ev(ns, "rerank")[-1]
    assert e["capability"] == "RERANK" and e["documents"] == 3 and e["top_n"] == 2 and e["agent_id"] == "example-memory-index"
    for bad in ({"model": "qwen_rerank_06b", "documents": ["a"]},
                {"model": "qwen_rerank_06b", "query": "q", "documents": []},
                {"model": "qwen_rerank_06b", "query": "q", "documents": ["a"], "top_n": 0}):
        ns["_hf_handle_rerank"](h, bad, 0.0, "/v1/rerank")
        assert h.last[0] == 400, bad


def test_rerank_capability_mismatch(ns):
    h = _Handler()
    ns["_hf_handle_rerank"](h, {"model": "harrier_06b", "query": "q", "documents": ["a"]}, 0.0, "/v1/rerank")
    assert h.last[0] == 400 and h.last[1]["error"]["code"] == "CAPABILITY_MISMATCH"


def test_classify_pairs_and_texts(ns):
    h = _Handler()
    ns["_hf_handle_classify"](h, {"model": "index_sufficiency_v8c1", "pairs": [["q", "p"], ["q2"]],
                                  "agent_id": "example-memory-index-access"}, 0.0, "/v1/classify")
    st, body, _ = h.last
    assert st == 200 and len(body["results"]) == 2 and body["num_labels"] == 1
    call = [c for c in ns["_HF_WORKER"].calls if c[1].endswith("/classify")][-1]
    assert call[2]["pairs"] == [["q", "p"], ["q2", None]]
    ns["_hf_handle_classify"](h, {"model": "index_sufficiency_v8c1", "texts": ["x"]}, 0.0, "/classify")
    assert h.last[0] == 200
    ns["_hf_handle_classify"](h, {"model": "index_sufficiency_v8c1"}, 0.0, "/classify")
    assert h.last[0] == 400
    assert _ev(ns, "classify")[-1]["capability"] == "CLASSIFY"


def test_rerank_and_classify_are_isolation_gated_too(ns):
    _iso._activate(ns, "TESTING", ttl_s=600)
    h = _Handler()
    ns["_hf_handle_rerank"](h, {"model": "qwen_rerank_06b", "query": "q", "documents": ["a"], "agent_id": "example-crawler"},
                            0.0, "/v1/rerank")
    assert h.last[0] == 503
    ns["_hf_handle_classify"](h, {"model": "index_sufficiency_v8c1", "texts": ["x"], "agent_id": "example-memory-index"},
                              0.0, "/v1/classify")
    assert h.last[0] == 200            # example-memory-index is memory roster


# ------------------------------------------------------------------- /models rows

def test_models_rows_unify_backends(ns):
    rows = ns["_hf_models_rows"](["nomic-embed-text:latest", "qwen3:8b"])
    by = {r["name"]: r for r in rows}
    assert by["nomic-embed-text:latest"]["backend"] == "ollama" and by["nomic-embed-text:latest"]["capability"] == "EMBED"
    assert by["qwen3:8b"]["capability"] == "GENERATE"
    assert by["harrier_06b"]["backend"] == "hf_worker" and by["harrier_06b"]["status"] == "loaded"
    assert by["harrier_06b"]["memory_mb"] == 1875 and by["harrier_06b"]["revision"] == "abc"
    assert by["harrier_27b"]["mode"] == "TEST-ONLY" and by["harrier_27b"]["exact_search_only"] is True
    assert by["harrier_06b"]["mode"] == "PROD-candidate" and by["harrier_06b"]["output_dims"] == 1024
    assert by["qwen_rerank_06b"]["capability"] == "RERANK"
    ns["_HF_WORKER"].down = True
    ns["_hf_refresh_registry"](force=True)
    rows = ns["_hf_models_rows"]([])
    assert {r["status"] for r in rows} == {"unknown"}           # stale-flagged, never "loaded"


# ------------------------------------------------ HELM-177 (e): known GPU tenants

def test_known_gpu_tenants_recorded_not_contamination(ns):
    ns["_conf"]["HELM_ISOLATION_KNOWN_GPU_TENANTS"] = "/opt/example-stt/,/opt/example-index/,/srv/helm-hf-worker/"   # deployment value (HELM-408: not a code default)
    _iso._activate(ns, "TESTING", ttl_s=600, owner_pid=os.getppid())
    csv = ("pid, process_name, used_gpu_memory\n"
           "4242, /usr/local/bin/ollama, 5000 MiB\n"
           "2746, /opt/example-stt/.venv/bin/python3, 1688 MiB\n"
           "8123, /opt/example-index/var/runtime/wtt-r1/venv/bin/python, 2761 MiB\n"
           "5555, /srv/helm-hf-worker/.venv/bin/python, 1900 MiB\n"
           "99999999, /usr/bin/python3, 4096 MiB\n")
    ns["_isolation_sample"](None, csv)
    c = ns["_ISOLATION"]["contamination"]
    assert len(c) == 1 and "pid=99999999" in c[0]["detail"]
    seen = ns["_ISOLATION"]["gpu_tenants_seen"]
    assert set(seen) == {"/opt/example-stt/", "/opt/example-index/", "/srv/helm-hf-worker/"}
    assert seen["/opt/example-stt/"]["pids"] == [2746] and seen["/opt/example-stt/"]["samples"] == 1
    body = ns["_isolation_body"]()
    assert body["gpu_tenants_seen"]["/opt/example-index/"]["mem"] == "2761 MiB"
    assert "/opt/example-stt/" in body["gpu_tenants_known"]


def test_known_gpu_tenants_conf_override(ns):
    ns["_conf"]["HELM_ISOLATION_KNOWN_GPU_TENANTS"] = "/opt/foo/, bar  # comment"
    assert ns["_isolation_known_gpu_tenants"]() == ["/opt/foo/", "bar"]
    assert ns["_isolation_known_tenant_match"]("/opt/example-stt/.venv/bin/python3") is None


# ------------------------------------------------------------- hf_call boundary

def test_hf_call_non_json_error_is_502_shaped(ns):
    class _Op:
        def __call__(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, io.BytesIO(b"<html>oops"))
    st, body = ns["_hf_call"]("/embed", {"x": 1}, 1.0, opener=_Op())
    assert st == 502 and body["error"]["code"] == "BACKEND_BAD_RESPONSE"


def test_hf_conf_precedence_and_bad_value(ns, monkeypatch):
    assert ns["_hf_conf"]("HELM_HF_TIMEOUT_S", float) == 300.0
    ns["_conf"]["HELM_HF_TIMEOUT_S"] = "12  # inline"
    assert ns["_hf_conf"]("HELM_HF_TIMEOUT_S", float) == 12.0
    monkeypatch.setenv("HELM_HF_TIMEOUT_S", "7")
    assert ns["_hf_conf"]("HELM_HF_TIMEOUT_S", float) == 7.0
    monkeypatch.setenv("HELM_HF_TIMEOUT_S", "seven")
    assert ns["_hf_conf"]("HELM_HF_TIMEOUT_S", float) == 300.0    # loud default, not a crash


# ------------------------------------------------------- review 20260925 regressions

def test_h1_stale_registry_never_blocks_the_divert_check(ns):
    """H-1: once a map exists, a stale TTL must not put a /status round trip on the
    embed path (Example-Memory's nomic embeds run _hf_is_worker_model on every call)."""
    import threading
    ns["_hf_refresh_registry"](force=True)
    n0 = len([c for c in ns["_HF_WORKER"].calls if c[1].endswith("/status")])
    gate = threading.Event()
    real = ns["_hf_call"]

    def slow_call(path, payload, timeout_s, opener=None):
        if path == "/status":
            gate.wait(5)
        return real(path, payload, timeout_s, opener)
    ns["_hf_call"] = slow_call
    ns["_HF_REG"]["ts"] = 1.0                       # force staleness
    t0 = __import__("time").monotonic()
    assert ns["_hf_is_worker_model"]("nomic-embed-text") is False
    assert ns["_hf_is_worker_model"]("harrier_06b") is True    # stale map still routes
    assert __import__("time").monotonic() - t0 < 1.0          # did not wait on the worker
    assert ns["_HF_REG"]["refreshing"] is True                 # single-flight: one in flight
    gate.set()
    for _ in range(50):
        if not ns["_HF_REG"]["refreshing"]:
            break
        __import__("time").sleep(0.02)
    assert ns["_HF_REG"]["refreshing"] is False
    assert len([c for c in ns["_HF_WORKER"].calls if c[1].endswith("/status")]) == n0 + 1


def test_h1_non_object_status_body_is_shaped_not_raised(ns):
    ns["_hf_call"] = lambda path, payload, timeout_s, opener=None: (200, ["not", "a", "dict"])
    reg = ns["_hf_refresh_registry"](force=True)
    assert reg["ok"] is False and "non-object" in reg["error"] and ns["_HF_REG"]["refreshing"] is False


def test_h2_short_embed_payload_is_502_not_empty_success(ns):
    real = ns["_hf_call"]

    def short(path, payload, timeout_s, opener=None):
        st, body = real(path, payload, timeout_s, opener)
        if path == "/embed":
            body = {**body, "embeddings": []}
        return st, body
    ns["_hf_call"] = short
    status, body, _ = _embed(ns, "harrier_06b")
    assert status == 502 and body["error"]["code"] == "BACKEND_BAD_RESPONSE"
    ev = _ev(ns, "embed_fail")[-1]
    assert ev["error_code"] == "BACKEND_BAD_RESPONSE" and ev["stage"] == "worker"
    assert not any(ns["_WAITING_ROOM"].snapshot()["inflight"].values())


def test_h2_partial_rerank_and_classify_are_502(ns):
    real = ns["_hf_call"]

    def partial(path, payload, timeout_s, opener=None):
        st, body = real(path, payload, timeout_s, opener)
        if path == "/rerank":
            body = {**body, "scored": 1}
        if path == "/classify":
            body = {**body, "results": body["results"][:1]}
        return st, body
    ns["_hf_call"] = partial
    h = _Handler()
    ns["_hf_handle_rerank"](h, {"model": "qwen_rerank_06b", "query": "q", "documents": ["a", "b"],
                                "agent_id": "example-grader-embed"}, 0.0, "/v1/rerank")
    assert h.last[0] == 502 and h.last[1]["error"]["code"] == "BACKEND_BAD_RESPONSE"
    ns["_hf_handle_classify"](h, {"model": "index_sufficiency_v8c1", "texts": ["a", "b"],
                                  "agent_id": "example-grader-embed"}, 0.0, "/v1/classify")
    assert h.last[0] == 502 and h.last[1]["error"]["code"] == "BACKEND_BAD_RESPONSE"
