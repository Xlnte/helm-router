"""HELM-361 (v3.8): cloud quota breaker for the MiniMax Token Plan (design 20261106_HELM361_DESIGN.md).

Pure module: no HELM imports, no network, no database, no logging, no threads, no clock of its
own (the caller passes ``now`` = epoch seconds). The proxy wraps one ``CloudQuotaBreaker`` with a
lock, logs the events from ``drain_events()`` and turns a ``Decision`` into the shaped 503.
Same structural precedent as ``lib/helm_lounge.py``: testable without the 18k-line proxy.

What it does
- ``is_plan_cap_429``: the Token Plan 429 ("Token Plan" / "(2056)" / the Chinese limit text) is its
  own class; any other 429 stays the HELM-357 ``rate_limited``.
- ``CloudQuotaBreaker`` per provider key: closed -> open after N consecutive quota 429s; open
  refuses until the estimated window reset; one probe at the estimate, then every probe interval;
  closed again on the first served call. Mode ``pace`` additionally spreads spend over the window.
- Retry-After source order: upstream hint -> learned window end -> next UTC hour boundary + grace,
  always clamped to [min_retry, max_retry].
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

MODES = ("off", "shadow", "breaker", "pace")

REASON_QUOTA = "quota_exhausted"
REASON_PROBE_PENDING = "quota_probe_pending"
REASON_PACED = "quota_paced"

SRC_UPSTREAM = "upstream_retry_after"
SRC_WINDOW = "learned_window"
SRC_HOUR = "hour_boundary"
SRC_PROBE = "probe_interval"
SRC_PACE = "pace"

CLOSED, OPEN, PROBE = "closed", "open", "probe"

ERROR_ID = "HELM-CLOUD-QUOTA"

# Every key is read per call by the proxy (env > helm.conf > this default). window_tokens None = unset.
DEFAULTS = {
    "mode": "off",
    "open_after": 3,
    "window_s": 18000,
    "boundary_grace_s": 30,
    "probe_interval_s": 300,
    "min_retry_s": 15,
    "max_retry_s": 3600,
    "window_tokens": None,
    "budget_safety": 0.95,
    "reserve": 0.20,
    "reserve_max_priority": 4,
    "release_at": 0.80,
    "avg_call_tokens": 2000,
}

HOUR_SNAP_S = 120      # a reset within this many seconds after :00 is read as "the window starts on the hour"
EWMA_BUDGET_ALPHA = 0.5
EWMA_CALL_ALPHA = 0.2

_MARKERS = ("token plan", "(2056)", "用量上限")


def is_plan_cap_429(status, body=None, err=None) -> bool:
    """True only for the Token Plan quota 429. ``body`` is the parsed upstream JSON (flat, or
    nested under ``error``); ``err`` is HELM's error text (``HTTP 429: {...}``), used when the
    body carries no message. Anything else on 429 (RPM limit, unknown shape) is False."""
    try:
        if int(status or 0) != 429:
            return False
    except (TypeError, ValueError):
        return False
    texts, types = [], []
    nodes = [body] if isinstance(body, dict) else []
    if nodes and isinstance(body.get("error"), dict):
        nodes.append(body["error"])
    if nodes and isinstance(body.get("base_resp"), dict):
        nodes.append(body["base_resp"])
    for n in nodes:
        for k in ("message", "status_msg", "msg"):
            if isinstance(n.get(k), str):
                texts.append(n[k])
        if isinstance(n.get("type"), str):
            types.append(n["type"])
    if not texts and isinstance(err, str):
        texts.append(err)
        if "rate_limit_error" in err:
            types.append("rate_limit_error")
    if "rate_limit_error" not in types:
        return False
    low = " ".join(texts).lower()
    return any(m in low for m in _MARKERS)


def floor_hour(now: float) -> float:
    return now - (now % 3600.0)


def iso_utc(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def clamp_retry(seconds: float, cfg: dict) -> float:
    return max(float(cfg["min_retry_s"]), min(float(seconds), float(cfg["max_retry_s"])))


@dataclass
class Decision:
    action: str                       # "admit" | "probe" | "refuse"
    reason: Optional[str] = None      # REASON_* when refuse
    retry_after_s: Optional[float] = None
    source: Optional[str] = None
    state: str = CLOSED
    snapshot: dict = field(default_factory=dict)

    @property
    def refuse(self) -> bool:
        return self.action == "refuse"


@dataclass
class _Key:
    state: str = CLOSED
    consecutive_quota_429: int = 0
    opened_at: Optional[float] = None
    reset_at: Optional[float] = None
    retry_source: Optional[str] = None
    probe_inflight: bool = False
    probe_started_at: Optional[float] = None
    window_start: Optional[float] = None
    spent: int = 0
    budget_ewma: Optional[float] = None
    budget_last: Optional[float] = None
    avg_call: Optional[float] = None
    learned_resets: list = field(default_factory=list)
    learned_budgets: list = field(default_factory=list)
    refused_total: int = 0
    refused_by_reason: dict = field(default_factory=dict)
    refused_by_priority: dict = field(default_factory=dict)
    probes_total: int = 0
    probe_failed_total: int = 0
    opens_total: int = 0
    shadow_would_refuse_total: int = 0
    pace_skipped_no_budget: int = 0


def _prio(priority) -> int:
    try:
        n = int(priority)
        return n if 1 <= n <= 7 else 6
    except (TypeError, ValueError):
        return 6      # unknown/absent = the platform default priority


class CloudQuotaBreaker:
    """Per provider key state machine. NOT thread-safe: the proxy holds one lock around calls."""

    def __init__(self):
        self._k: dict = {}
        self._events: list = []

    # ------------------------------------------------------------------ helpers
    def _key(self, pkey) -> _Key:
        st = self._k.get(pkey)
        if st is None:
            st = self._k[pkey] = _Key()
        return st

    def _emit(self, pkey, st, frm, to, trigger, now, **ev):
        self._events.append({"event": "cloud_quota_state", "provider_key": pkey, "from": frm, "to": to,
                             "trigger": trigger, "consecutive_quota_429": st.consecutive_quota_429,
                             "reset_estimate_at": iso_utc(st.reset_at), "retry_after_source": st.retry_source,
                             "window_start": iso_utc(st.window_start), "window_spent_tokens": st.spent, **ev})

    def drain_events(self) -> list:
        out, self._events = self._events, []
        return out

    def budget(self, st: _Key, cfg: dict):
        """(tokens, source). Pinned window_tokens wins; else min(EWMA, last sample) * safety."""
        pinned = cfg.get("window_tokens")
        if pinned:
            return float(pinned), "configured"
        if st.budget_ewma is None:
            return None, None
        base = min(st.budget_ewma, st.budget_last if st.budget_last is not None else st.budget_ewma)
        return base * float(cfg["budget_safety"]), "learned"

    def _roll(self, st: _Key, now: float, cfg: dict) -> None:
        """The plan resets 'regardless of usage': a quiet window must not carry its spend forward."""
        if st.window_start is not None and now - st.window_start >= float(cfg["window_s"]):
            st.window_start = floor_hour(now)
            st.spent = 0

    def _estimate_reset(self, st: _Key, now: float, cfg: dict, hint: Optional[float]):
        if hint is not None:
            return now + clamp_retry(hint, cfg), SRC_UPSTREAM
        if st.window_start is not None:
            end = st.window_start + float(cfg["window_s"])
            if end > now:
                return now + clamp_retry(end - now, cfg), SRC_WINDOW
        boundary = floor_hour(now) + 3600.0 + float(cfg["boundary_grace_s"])
        return now + clamp_retry(boundary - now, cfg), SRC_HOUR

    # ------------------------------------------------------------------ decide
    def decide(self, pkey, priority, now: float, cfg: dict) -> Decision:
        """Admission. Mutates only breaker bookkeeping (probe slot, counters, state open -> probe)."""
        st = self._key(pkey)
        p = _prio(priority)
        shadow = cfg.get("mode") == "shadow"
        d = self._decide(pkey, st, p, now, cfg)
        if d.refuse:
            if shadow:
                st.shadow_would_refuse_total += 1
            else:
                st.refused_total += 1
                st.refused_by_reason[d.reason] = st.refused_by_reason.get(d.reason, 0) + 1
                k = f"P{p}"
                st.refused_by_priority[k] = st.refused_by_priority.get(k, 0) + 1
        d.snapshot = self.snapshot_key(st, now, cfg)
        return d

    def _decide(self, pkey, st: _Key, p: int, now: float, cfg: dict) -> Decision:
        if st.state == OPEN:
            if st.reset_at is not None and now < st.reset_at:
                return Decision("refuse", REASON_QUOTA, st.reset_at - now, st.retry_source, OPEN)
            self._emit(pkey, st, OPEN, PROBE, "reset_estimate_reached", now)
            st.state = PROBE
            st.probe_inflight = False
        if st.state == PROBE:
            stale = (st.probe_inflight and st.probe_started_at is not None
                     and now - st.probe_started_at >= float(cfg["probe_interval_s"]))
            if st.probe_inflight and not stale:
                # review F-2: a probe answers in seconds (p50 6 s), so the wait is the floor,
                # not the probe interval; a caller that honours it is back within ~15 s.
                return Decision("refuse", REASON_PROBE_PENDING, float(cfg["min_retry_s"]), SRC_PROBE, PROBE)
            st.probe_inflight = True
            st.probe_started_at = now
            st.probes_total += 1
            return Decision("probe", state=PROBE)
        if cfg.get("mode") == "pace":
            return self._pace(st, p, now, cfg)
        return Decision("admit", state=CLOSED)

    def _pace(self, st: _Key, p: int, now: float, cfg: dict) -> Decision:
        """D4. Inert (admit) without a budget or without an observed window start."""
        self._roll(st, now, cfg)
        B, _src = self.budget(st, cfg)
        if B is None:
            st.pace_skipped_no_budget += 1
            return Decision("admit", state=CLOSED)
        if st.window_start is None:
            return Decision("admit", state=CLOSED)
        W = float(cfg["window_s"])
        elapsed = max(0.0, min(1.0, (now - st.window_start) / W))
        avg = st.avg_call or float(cfg["avg_call_tokens"])
        R = float(cfg["reserve"])
        rel = float(cfg["release_at"])
        if p <= int(cfg["reserve_max_priority"]) or elapsed >= rel:
            if st.spent + avg < B:
                return Decision("admit", state=CLOSED)
            wait = (st.window_start + W) - now        # nothing left: wait for the window end
            return Decision("refuse", REASON_PACED, clamp_retry(wait, cfg), SRC_PACE, CLOSED)
        # P5/P6/P7 before release: the pace line climbs to B*(1-R) at RELEASE_AT of the window
        limit_cap = B * (1.0 - R)
        line = limit_cap * min(1.0, elapsed / rel) if rel > 0 else limit_cap
        if st.spent + avg < line:
            return Decision("admit", state=CLOSED)
        slope = limit_cap / (W * rel) if rel > 0 else 0.0            # tokens per second
        time_to_release = max(0.0, (rel - elapsed) * W)
        need = st.spent + avg - line
        wait = time_to_release if (slope <= 0 or st.spent + avg >= limit_cap or need / slope > time_to_release) \
            else need / slope
        return Decision("refuse", REASON_PACED, clamp_retry(wait, cfg), SRC_PACE, CLOSED)

    # ------------------------------------------------------------------ observe
    def observe(self, pkey, outcome: str, tokens: Optional[int], now: float, cfg: dict,
                retry_after: Optional[float] = None) -> None:
        """outcome: 'served' | 'quota_429' | 'other'. tokens = prompt+completion (None when absent)."""
        st = self._key(pkey)
        if outcome == "served":
            self._served(pkey, st, tokens, now, cfg)
        elif outcome == "quota_429":
            self._quota_429(pkey, st, now, cfg, retry_after)
        else:
            if st.state == PROBE:
                st.probe_inflight = False      # next arrival probes again (bounded by the interval)

    def _served(self, pkey, st: _Key, tokens, now, cfg):
        tok = int(tokens) if isinstance(tokens, (int, float)) and not isinstance(tokens, bool) and tokens >= 0 else 0
        if tok:
            a = EWMA_CALL_ALPHA
            st.avg_call = float(tok) if st.avg_call is None else (1 - a) * st.avg_call + a * tok
        if st.state in (OPEN, PROBE):
            frm = st.state
            st.learned_resets = (st.learned_resets + [iso_utc(now)])[-8:]
            snapped = (now - floor_hour(now)) <= HOUR_SNAP_S
            st.window_start = floor_hour(now) if snapped else now
            st.spent = tok
            st.consecutive_quota_429 = 0
            st.state = CLOSED
            st.probe_inflight = False
            st.opened_at = None
            self._emit(pkey, st, frm, CLOSED, "served", now, window_snapped_to_hour=snapped)
            st.reset_at = None
            st.retry_source = None
            return
        st.consecutive_quota_429 = 0
        self._roll(st, now, cfg)
        st.spent += tok     # window unknown: bookkeeping only; a budget sample needs a known window_start

    def _quota_429(self, pkey, st: _Key, now, cfg, hint):
        st.consecutive_quota_429 += 1
        if st.state == PROBE:
            st.probe_failed_total += 1
            st.probe_inflight = False
            st.state = OPEN
            # review F-1: an upstream hint or a learned window end that is still ahead
            # survives a failed probe (the internal reset is clamped to max_retry_s, so a long
            # window is probed hourly, not every probe interval). Only the hour-boundary guess,
            # which this probe just disproved, falls back to the probe cadence.
            est, src = self._estimate_reset(st, now, cfg, hint)
            if src == SRC_HOUR:
                est, src = now + float(cfg["probe_interval_s"]), SRC_PROBE
            st.reset_at, st.retry_source = est, src
            self._emit(pkey, st, PROBE, OPEN, "probe_quota_429", now)
            return
        if st.state == OPEN:
            return
        if st.consecutive_quota_429 < int(cfg["open_after"]):
            return
        if st.window_start is not None and st.spent > 0:
            self._learn_budget(st, float(st.spent))
        st.state = OPEN
        st.opened_at = now
        st.opens_total += 1
        st.reset_at, st.retry_source = self._estimate_reset(st, now, cfg, hint)
        self._emit(pkey, st, CLOSED, OPEN, "consecutive_quota_429", now)

    def _learn_budget(self, st: _Key, sample: float):
        st.learned_budgets = (st.learned_budgets + [int(sample)])[-8:]
        st.budget_last = sample
        st.budget_ewma = sample if st.budget_ewma is None else (
            EWMA_BUDGET_ALPHA * sample + (1 - EWMA_BUDGET_ALPHA) * st.budget_ewma)

    # ------------------------------------------------------------------ visibility
    def snapshot_key(self, st: _Key, now: float, cfg: dict) -> dict:
        B, bsrc = self.budget(st, cfg)
        W = float(cfg["window_s"])
        elapsed_pct = None
        if st.window_start is not None:
            elapsed_pct = round(max(0.0, min(1.0, (now - st.window_start) / W)) * 100, 1)
        return {"state": st.state, "consecutive_quota_429": st.consecutive_quota_429,
                "opened_at": iso_utc(st.opened_at), "reset_estimate_at": iso_utc(st.reset_at),
                "retry_after_source": st.retry_source,
                "window": {"start": iso_utc(st.window_start), "budget_tokens": int(B) if B else None,
                           "budget_source": bsrc, "spent_tokens": st.spent, "elapsed_pct": elapsed_pct},
                "refused_total": st.refused_total, "refused_by_reason": dict(st.refused_by_reason),
                "refused_by_priority": dict(st.refused_by_priority), "probes_total": st.probes_total,
                "probe_failed_total": st.probe_failed_total, "opens_total": st.opens_total,
                "learned_resets": st.learned_resets[-5:], "learned_budgets": st.learned_budgets[-5:],
                "shadow_would_refuse_total": st.shadow_would_refuse_total,
                "pace_skipped_no_budget": st.pace_skipped_no_budget}

    def snapshot(self, now: float, cfg: dict) -> dict:
        return {k: self.snapshot_key(v, now, cfg) for k, v in self._k.items()}


def refusal_headers(reason: str, retry_after_s: float, fallback: str) -> dict:
    return {"Retry-After": str(int(math.ceil(retry_after_s))), "X-Helm-Cloud-Reason": reason,
            "X-Helm-Cloud-Fallback": fallback, "X-Helm-Provider-Region": "CN",
            "X-HELM-Retry-After-Ms": str(int(round(retry_after_s * 1000)))}
