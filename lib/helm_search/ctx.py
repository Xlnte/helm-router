"""SearchContext: everything the package needs from the proxy, INJECTED as callables, so the
package never imports the 17k-line proxy (no circular import; tests pass fakes).

Counters live at module level so they survive /reload (ctx is rebuilt on every reload)."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from .config import SearchConfig, parse_search_config
from .registry import Registry, build_registry


class Counters:
    """Thread-safe labelled counters. SEAM (telemetry ticket): exposed on /metrics."""

    def __init__(self):
        self._lock = threading.Lock()
        self._d: dict = {}

    def inc(self, name: str, n: int = 1, **labels) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._d[key] = self._d.get(key, 0) + n

    def get(self, name: str, **labels) -> int:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            return self._d.get(key, 0)

    def total(self, name: str) -> int:
        with self._lock:
            return sum(v for (n, _l), v in self._d.items() if n == name)

    def snapshot(self) -> dict:
        with self._lock:
            return {(n if not l else n + "{" + ",".join(f"{k}={v}" for k, v in l) + "}"): v
                    for (n, l), v in self._d.items()}


COUNTERS = Counters()


@dataclass
class SearchContext:
    cfg: SearchConfig
    registry: Registry
    routes: Callable            # -> routes dict (live)
    priorities: Callable        # -> priorities dict (live)
    log_line: Callable
    counters: Counters
    spark_only: Callable        # -> bool
    gate_enabled: Callable      # -> bool (panic gate)
    isolation_mode: Callable    # -> str
    is_memory_floor: Callable   # (aid) -> bool
    is_sovereignty_blocked: Callable
    never_cloud_flag: Callable  # (raw) -> bool, fail closed
    resolve_priority: Callable  # (aid, explicit) -> int
    cloud_wr: object            # WaitingRoom-like: admit(room, priority, alive=) / release(room)
    client_alive: Callable      # -> callable | None
    client_gone_body: Callable
    # SEAMS - None until their tickets land; the pipeline FAILS CLOSED while they are None.
    guards: Optional[Callable] = None     # (ctx, req, request_id) -> Refusal | None   (B1/B2)
    inbound: Optional[Callable] = None    # (ctx, req, results) -> (tagged results, verification dict)  (D)


def build_ctx(*, routes, priorities, log_line, spark_only, gate_enabled, isolation_mode, is_memory_floor,
              is_sovereignty_blocked, never_cloud_flag, resolve_priority, cloud_wr, client_alive,
              client_gone_body, json_post_bearer, getenv=os.environ.get,
              local_route: Optional[Callable] = None) -> SearchContext:
    """Never raises: a broken ``search:`` block yields a disabled config + a logged error.

    HELM-343: ``local_route(payload, timeout_s) -> (status, body)`` is the proxy's in-process /route core.
    Given it, B1/B2 are a ``GuardRunner`` on ``ctx.guards``; without it ``ctx.guards`` stays None and
    canary/open refuse ``guard_unavailable`` (fail closed)."""
    r = routes() or {}
    cfg = parse_search_config(r.get("search"))
    for e in cfg.errors:
        log_line({"event": "search_config_invalid", "error": e})
        COUNTERS.inc("search_config_invalid_total")
    reg = build_registry(cfg, r, json_post_bearer, getenv)
    for name, why in reg.skipped.items():
        log_line({"event": "search_provider_skipped", "provider": name, "reason": why})
    _check_denylist(cfg, log_line)
    ctx = SearchContext(cfg=cfg, registry=reg, routes=routes, priorities=priorities, log_line=log_line,
                        counters=COUNTERS, spark_only=spark_only, gate_enabled=gate_enabled,
                        isolation_mode=isolation_mode, is_memory_floor=is_memory_floor,
                        is_sovereignty_blocked=is_sovereignty_blocked, never_cloud_flag=never_cloud_flag,
                        resolve_priority=resolve_priority, cloud_wr=cloud_wr, client_alive=client_alive,
                        client_gone_body=client_gone_body)
    ctx.guards = _build_guards(cfg, local_route, log_line)
    return ctx


def _build_guards(cfg: SearchConfig, local_route, log_line):
    """-> GuardRunner | None. None is logged (``search_guards_not_built``) whenever search is enabled,
    so a canary that refuses everything guard_unavailable has its cause on the reload line."""
    g = cfg.guard
    why = None
    if local_route is None:
        why = "no_local_route"
    elif str(g["model_a"]).strip() == str(g["model_b"]).strip():
        why = "model_a_equals_model_b"      # parse_search_config has already forced search off
    elif not all(str(g[k]).strip().startswith("helm/") for k in ("model_a", "model_b")):
        why = "guard_model_not_semantic"    # FILE-H: /route ignores literal names; parse_search_config forced off
    if why is None:
        try:
            from .guards import GuardRunner
            runner = GuardRunner(local_route, g["model_a"], g["model_b"], g["priority_cap"], g["timeout_s"],
                                 cache_ttl_s=g["verdict_cache_ttl_s"], cache_max=g["verdict_cache_max"])
        except Exception as exc:  # noqa: BLE001 - reload must not raise; logged + counted, guards stay None
            COUNTERS.inc("search_guards_build_failed_total")
            why = f"build_failed: {type(exc).__name__}: {exc}"[:200]
        else:
            log_line({"event": "search_guards_built", "model_a": runner.model_a, "model_b": runner.model_b,
                      "priority_cap": runner.priority_cap, "timeout_s": runner.timeout_s})
            return runner
    if cfg.enabled:
        log_line({"event": "search_guards_not_built", "reason": why})
    return None


def _check_denylist(cfg: SearchConfig, log_line) -> None:
    """HELM-343 FILE-3: say ONCE PER RELOAD, loudly, when B0 rule 7 cannot run (absent file, or a file
    helm-proxy's user cannot read). Per-request it is still counted (search_denylist_missing_total)."""
    path = str(cfg.guard.get("denylist_file") or "")
    if not path:
        state = "disabled_in_config"
    else:
        try:
            os.stat(path)
            state = None if os.access(path, os.R_OK) else "unreadable"
        except PermissionError:     # a 0700 parent dir (the old <ops-tree>/forge/.secrets/prod default)
            state = "unreadable"
        except OSError:
            state = "absent"
        if state is None:
            return
    COUNTERS.inc("search_denylist_unusable_total", state=state)
    log_line({"event": "search_denylist_missing", "level": "error" if cfg.enabled else "warning",
              "path": path, "state": state,
              "note": "B0 rule 7 (private names) is skipped; B1/B2 carry the name check alone"})
