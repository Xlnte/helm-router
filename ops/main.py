"""tg_helm lane handler. WS11 / WS12 (endpoints corrected 2026-05-26).

Surface HELM proxy controls into TG. Talks to helm-proxy-v2.py at
127.0.0.1:18790. Commands are mapped to the routes helm-proxy ACTUALLY
exposes:

    GET  /healthz                - liveness + spark_only_mode
    GET  /models                 - tier table + ollama inventory
    GET  /helm                   - monitor/spend rollup (if MONITOR_ENABLED)
    POST /route                  - real routing decision + dispatch

There is no /tiers, GET /route, /warm, /unload, /spend, /fallback or
/health on helm-proxy; earlier versions of this file assumed those and 404'd.
"""
from __future__ import annotations

import logging
import os
import time

import requests

HELM_URL = os.environ.get("HELM_URL", "http://127.0.0.1:18790")

log = logging.getLogger("helm_ops")

HELM_COMMANDS = {
    "/helm_tiers", "/helm_route", "/warm", "/unload",
    "/helm_spend", "/helm_fallback", "/helm_status",
}


def handle_helm_command(cmd: str, args: str = "") -> str:
    cmd = cmd.lower().strip()
    try:
        if cmd == "/helm_tiers":
            return _tiers()
        if cmd == "/helm_route":
            return _route(args)
        if cmd == "/warm":
            return _warm()
        if cmd == "/unload":
            return _unload(args)
        if cmd == "/helm_spend":
            return _spend(args)
        if cmd == "/helm_fallback":
            return _fallback()
        if cmd == "/helm_status":
            return _helm_status_rollup()
        return f"FAILED_PARSE unknown helm command: {cmd}"
    except Exception as e:
        log.exception("helm cmd failed: %s", cmd)
        return f"FAILED_BACKEND {cmd}: {type(e).__name__}: {e}"


def _get(path: str, timeout: float = 5.0):
    t0 = time.time()
    r = requests.get(f"{HELM_URL}{path}", timeout=timeout)
    return r, int((time.time() - t0) * 1000)


def _models():
    """GET /models -> {tiers:[{key,provider,model}], ollama_installed:[], openrouter_keyed:bool}"""
    r, ms = _get("/models")
    r.raise_for_status()
    return r.json(), ms


def _tiers() -> str:
    data, ms = _models()
    tiers = data.get("tiers", [])
    lines = [f"{t.get('key')}: {t.get('provider')}/{t.get('model')}" for t in tiers]
    body = "\n".join(f"   - {l}" for l in lines) if lines else "   (none)"
    return (
        "[DONE] HELM TIERS\n\n"
        f"1. Tiers ({len(tiers)}) in {ms}ms:\n{body}\n"
        f"2. Ollama installed: {len(data.get('ollama_installed', []))} models\n"
        f"3. OpenRouter keyed: {data.get('openrouter_keyed')}\n"
    )


def _route(args: str) -> str:
    """POST /route with the intent as a tiny prompt; report the tier HELM picked."""
    if not args:
        return "FAILED_PARSE /helm_route requires: <task_type or intent text>"
    payload = {
        "task_type": args.strip(),
        "agent_id": "tg-helm-route-probe",
        "messages": [{"role": "user", "content": "ping"}],
        "stream": False,
    }
    t0 = time.time()
    r = requests.post(f"{HELM_URL}/route", json=payload, timeout=30)
    ms = int((time.time() - t0) * 1000)
    try:
        j = r.json()
    except Exception:
        j = {}
    tier = j.get("tier") or j.get("tier_key") or j.get("route_level") or "?"
    model = j.get("model") or (j.get("tier_spec") or {}).get("model") or "?"
    return (
        f"[DONE] HELM ROUTE for '{args}'\n\n"
        f"1. HTTP {r.status_code} in {ms}ms\n"
        f"2. Tier: {tier}\n"
        f"3. Model: {model}\n"
    )


def _warm() -> str:
    """No /warm endpoint exists; warming = a trivial local dispatch via /route."""
    payload = {
        "task_type": "drafting",
        "agent_id": "tg-helm-warm",
        "messages": [{"role": "user", "content": "ping"}],
        "stream": False,
    }
    t0 = time.time()
    r = requests.post(f"{HELM_URL}/route", json=payload, timeout=60)
    ms = int((time.time() - t0) * 1000)
    return f"[DONE] HELM WARM PROBE (local tier): HTTP {r.status_code} in {ms}ms"


def _unload(model: str) -> str:
    """helm-proxy does not proxy model unload; this is an Ollama-side operation."""
    return (
        "[WAITING_APPROVAL] HELM UNLOAD\n\n"
        "1. helm-proxy has no /unload route (unload is an Ollama operation).\n"
        f"2. Manual: on spark run  ollama stop {model or '<model>'}\n"
        "3. Or set keep_alive=0 on the next call to that model.\n"
    )


def _spend(args: str) -> str:
    """GET /helm -> monitor rollup (includes spend) when MONITOR_ENABLED."""
    scope = args.strip() or "today"
    try:
        r, ms = _get("/helm")
    except requests.RequestException as e:
        return (
            "[FAILED_BACKEND] HELM SPEND\n\n"
            f"1. /helm monitor route unreachable: {type(e).__name__}\n"
            "2. helm-proxy monitor subsystem may be down (it serves /helm).\n"
            "3. Action: check helm-proxy log for helm_monitor import/runtime errors.\n"
        )
    if r.status_code == 503:
        return (
            "[FAILED_BACKEND] HELM SPEND\n\n"
            "1. monitor subsystem not available (helm_monitor import failed)\n"
            "2. Action: check helm-proxy startup log for monitor import errors\n"
        )
    try:
        report = r.json().get("status", r.text[:400])
    except Exception:
        report = r.text[:400]
    return f"[DONE] HELM SPEND scope={scope} (HTTP {r.status_code} in {ms}ms)\n\n{report}"


def _fallback() -> str:
    """Fallback chain is config (helm-routes.yaml); surface tiers from /models."""
    data, ms = _models()
    tiers = data.get("tiers", [])
    chain = " -> ".join(t.get("key", "?") for t in tiers) or "(none)"
    return (
        "[DONE] HELM FALLBACK CHAIN\n\n"
        f"1. Tier order (from /models, {ms}ms): {chain}\n"
        "2. Per-classification overrides live in helm-routes.yaml.\n"
        "3. Cloud gate honored when spark_only_mode is on (see /helm_status).\n"
    )


def _helm_status_rollup() -> str:
    try:
        r, ms = _get("/healthz")
        j = r.json() if r.status_code == 200 else {}
        spark_only = j.get("spark_only_mode")
        return (
            "HELM ROLLUP\n"
            f"- {HELM_URL}/healthz: HTTP {r.status_code} in {ms}ms\n"
            f"- spark_only_mode: {spark_only}"
        )
    except Exception as e:
        return f"HELM ROLLUP\n- {HELM_URL}: unreachable ({type(e).__name__})"
