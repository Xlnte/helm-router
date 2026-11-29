# VENDORED COPY. Canonical source: <ops-tree>/lib/outbound_gate.py
# Re-copy whenever the canonical file changes. (<service-user> cannot read <ops-tree>.)

"""Global outbound kill-switch (EMVR-10).

One shared flag file gates every paid/externally-visible outbound channel:
  - SMTP email send
  - LinkedIn Connect clicks
  - HELM cloud-tier LLM calls (LOCAL tiers still flow — they cost nothing)

Usage (consumer):
    from lib.outbound_gate import is_outbound_enabled
    if not is_outbound_enabled():
        log.warning("outbound gate CLOSED — suppressing")
        return

Usage (operator, typically from tg_bot /panic command):
    from lib import outbound_gate
    outbound_gate.panic(duration_hours=24, set_by="operator", reason="LI soft-ban")
    outbound_gate.resume(cleared_by="operator")
    st = outbound_gate.status()

Design:
  - FLAG ABSENT or expired  => outbound ENABLED (fail-open)
  - FLAG present + valid + enabled=false => outbound DISABLED
  - Malformed file => fail-open + log warning
  - Per-process 60s cache so consumers can call on every outbound attempt without
    slamming the filesystem.

Flag file shape (JSON, UTF-8):
    {
        "enabled": false,
        "expires_at": "2026-04-24T21:00:00Z",
        "set_by": "operator",
        "set_at":     "2026-04-23T21:00:00Z",
        "reason": "LI soft-ban"
    }

Time format: RFC3339 / ISO-8601 UTC with trailing Z.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

log = logging.getLogger("lib.outbound_gate")

# --- Constants -------------------------------------------------------------

FLAG_PATH: str = os.environ.get("OUTBOUND_GATE_PATH", "/var/run/outbound_gate/gate.json")
CACHE_TTL_SEC: int = 60

# --- Internal cache --------------------------------------------------------

_cache_lock = threading.Lock()
_cache: Dict[str, Any] = {
    "value": None,          # cached bool or None if unset
    "expires_epoch": 0.0,   # monotonic-ish epoch cutoff
}


def _reset_cache_for_tests() -> None:
    """Clear the 60s cache. Exposed for tests only."""
    with _cache_lock:
        _cache["value"] = None
        _cache["expires_epoch"] = 0.0


# --- Time helpers ----------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_utc(dt: datetime) -> str:
    """Format as ISO-8601 UTC with trailing Z."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(s: str) -> Optional[datetime]:
    """Parse an ISO-8601/RFC3339 UTC string. Returns None on malformed input."""
    if not s:
        return None
    try:
        s = s.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    except Exception:
        return None


# --- Disk I/O --------------------------------------------------------------

def _read_flag_file() -> Optional[Dict[str, Any]]:
    """Read and parse the flag file. Returns None if absent OR malformed.

    Malformed JSON is logged at WARNING level; caller treats None as
    "fail-open" (i.e. outbound ENABLED).
    """
    try:
        with open(FLAG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
        log.warning(f"outbound_gate: malformed/unreadable flag at {FLAG_PATH}: {e}")
        return None


def _write_flag_file(payload: Dict[str, Any]) -> None:
    """Atomic-ish write: temp + rename. Caller must have write access."""
    tmp = FLAG_PATH + ".tmp"
    # Best-effort ensure parent dir exists (no-op if /var/run already there).
    parent = os.path.dirname(FLAG_PATH)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, mode=0o775, exist_ok=True)
        except OSError as e:
            log.warning(f"outbound_gate: cannot create parent {parent}: {e}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, FLAG_PATH)


def _delete_flag_file() -> None:
    try:
        os.unlink(FLAG_PATH)
    except FileNotFoundError:
        return
    except OSError as e:
        log.warning(f"outbound_gate: cannot delete flag {FLAG_PATH}: {e}")


# --- Interpretation --------------------------------------------------------

def _evaluate(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Turn raw flag payload into a decision dict.

    Returns:
        {
            "enabled": bool,           # what consumers act on
            "expires_at": str | "",    # ISO-8601 or empty
            "set_by":    str | "",
            "set_at":    str | "",
            "reason":    str | "",
            "expired":   bool,         # True iff flag was present but stale
        }
    """
    # No flag = fail-open ENABLED.
    if not raw or not isinstance(raw, dict):
        return {"enabled": True, "expires_at": "", "set_by": "", "set_at": "",
                "reason": "", "expired": False}

    disabled = (raw.get("enabled") is False)
    expires_at_raw = raw.get("expires_at") or ""
    set_by = raw.get("set_by") or ""
    set_at = raw.get("set_at") or ""
    reason = raw.get("reason") or ""

    if not disabled:
        # Flag exists but says enabled — treat as ENABLED.
        return {"enabled": True, "expires_at": expires_at_raw, "set_by": set_by,
                "set_at": set_at, "reason": reason, "expired": False}

    # Check expiry.
    expires_dt = _parse_utc(expires_at_raw)
    if expires_dt is None:
        # Missing/malformed expires_at on a disable flag => treat as expired (fail-open).
        log.warning("outbound_gate: disable flag has unparseable expires_at — fail-open")
        return {"enabled": True, "expires_at": expires_at_raw, "set_by": set_by,
                "set_at": set_at, "reason": reason, "expired": True}

    if _utcnow() >= expires_dt:
        return {"enabled": True, "expires_at": expires_at_raw, "set_by": set_by,
                "set_at": set_at, "reason": reason, "expired": True}

    # Disabled, not expired.
    return {"enabled": False, "expires_at": expires_at_raw, "set_by": set_by,
            "set_at": set_at, "reason": reason, "expired": False}


# --- Public API ------------------------------------------------------------

def is_outbound_enabled() -> bool:
    """Fast, 60s-cached boolean check. Safe to call on every outbound attempt.

    Returns True if:
      * flag file is absent, OR
      * flag file is malformed (fail-open), OR
      * flag file exists but has expired, OR
      * flag file explicitly says enabled=true.

    Returns False only if flag exists AND enabled=false AND not expired.
    """
    import time as _t
    now = _t.monotonic()
    with _cache_lock:
        if _cache["value"] is not None and now < _cache["expires_epoch"]:
            return _cache["value"]

    try:
        raw = _read_flag_file()
        decision = _evaluate(raw)
        value = bool(decision["enabled"])
    except Exception as e:
        # Paranoid last-ditch fail-open: a bug in the helper must not block outbound.
        log.warning(f"outbound_gate: unexpected error, fail-open: {e}")
        value = True

    with _cache_lock:
        _cache["value"] = value
        _cache["expires_epoch"] = now + CACHE_TTL_SEC
    return value


def panic(duration_hours: int = 24, set_by: str = "unknown", reason: str = "") -> Dict[str, Any]:
    """Write the flag to disable outbound for `duration_hours` (default 24h).

    Returns the status dict after writing.
    """
    if duration_hours <= 0:
        raise ValueError("duration_hours must be > 0")
    now = _utcnow()
    expires = now + timedelta(hours=duration_hours)
    payload = {
        "enabled": False,
        "expires_at": _fmt_utc(expires),
        "set_by": set_by or "unknown",
        "set_at": _fmt_utc(now),
        "reason": reason or "",
    }
    _write_flag_file(payload)
    _reset_cache_for_tests()
    log.warning(
        f"outbound_gate: PANIC set by {set_by!r} for {duration_hours}h "
        f"reason={reason!r} expires_at={payload['expires_at']}"
    )
    return status()


def resume(cleared_by: str = "unknown") -> Dict[str, Any]:
    """Clear the flag early — outbound re-enabled immediately.

    Returns the status dict after clearing.
    """
    _delete_flag_file()
    _reset_cache_for_tests()
    log.warning(f"outbound_gate: RESUME cleared by {cleared_by!r}")
    return status()


def status() -> Dict[str, Any]:
    """Return the current gate status.

    Shape:
        {
            "enabled":    bool,
            "expires_at": str,   # ISO-8601 or ""
            "set_by":     str,
            "set_at":     str,
            "reason":     str,
            "expired":    bool,  # True iff flag was present but stale
        }
    """
    raw = _read_flag_file()
    return _evaluate(raw)
