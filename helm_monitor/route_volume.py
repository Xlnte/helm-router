"""
HELM Monitor — route-volume tally for the nightly digest (HELM-258).

Reads HELM's structured event log — /var/log/helm/route.jsonl, the same file
helm-proxy-v2.py appends to and telemetry/ingest.py tails — and counts the
request-completion events of the trailing window (default 24 h).

Why this is a module and not the inline python helm-digest.sh used to carry:

* The script set HELM_LOG=/var/log/helm/route.jsonl but never ``export``ed it,
  so the inline python saw only its own default, /tmp/helm.log — a path that
  has not existed since HELM-106 — and printed "helm.log missing" every night.
* It counted only ``event == "route"`` (the /route endpoint). The OpenAI- and
  Ollama-shaped paths log ``legacy_route`` / ``legacy_generate``, embeddings log
  ``embed`` (see ``_LIVE_EVENT_TYPES`` in helm-proxy-v2.py), so the number was
  wrong even on the nights the file was found (301 vs 3,264 + 13,554 on
  20261018).
* logrotate rotates route.jsonl weekly with copytruncate, so once a week a 24 h
  window straddles route.jsonl.1. The rotated file is read only when its mtime
  is inside the window.

Fail-open rule (five points): a missing or unreadable log is
reported by path and is distinguishable by shape (``degraded`` + ``problems``)
from "0 events"; it is never collapsed to zero.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from lib import config_paths as _config_paths

# Mirror of helm-proxy-v2.py ``_LIVE_EVENT_TYPES``: the events that mean "one
# request completed through HELM". helm-proxy-v2.py is an 11k-line script, not
# an importable package, so the tuple is copied; keep the two in step.
COMPLETION_EVENTS = ("route", "legacy_route", "legacy_generate", "embed", "classify")

DEFAULT_LOG_PATH = os.path.join(_config_paths.DEFAULT_LOG_DIR, "route.jsonl")   # HELM-495

# Cheap pre-filter so a 160 MB week-end file is not json.loads()ed line by line:
# pull the ISO timestamp out of the raw line and compare as text first.
_TS_RE = re.compile(r'"ts":\s*"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+)')


@dataclass
class RouteVolume:
    window_hours: int
    total: int = 0
    errors: int = 0
    gpu_blocked: int = 0
    by_event: dict = field(default_factory=dict)
    by_provider: dict = field(default_factory=dict)
    by_classification: dict = field(default_factory=dict)
    files_read: list = field(default_factory=list)
    files_skipped: list = field(default_factory=list)   # rotated files older than the window
    bad_lines: int = 0
    problems: list = field(default_factory=list)        # human-readable; non-empty => degraded

    @property
    def degraded(self) -> bool:
        return bool(self.problems)


def candidate_paths(primary: str = DEFAULT_LOG_PATH) -> list[str]:
    """Oldest-first list of files that can hold events of the window: the most
    recent rotated copy (``<primary>.1``, uncompressed thanks to delaycompress)
    then the live file."""
    return [primary + ".1", primary]


def _parse_ts(raw: str) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def tally(paths: Iterable[str], now: Optional[datetime] = None,
          window_hours: int = 24) -> RouteVolume:
    """Count completion events with ``ts >= now - window`` across ``paths``.

    The last path is treated as the live file: if it is missing or unreadable
    that is a problem. Earlier paths are rotated copies: missing is fine,
    older-than-window (by mtime) is skipped without reading.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=window_hours)
    cutoff_text = cutoff.strftime("%Y-%m-%dT%H:%M:%S")
    rv = RouteVolume(window_hours=window_hours)
    paths = list(paths)

    for i, path in enumerate(paths):
        is_live = i == len(paths) - 1
        try:
            st = os.stat(path)
        except FileNotFoundError:
            if is_live:
                rv.problems.append(f"route log missing: {path}")
            continue
        except OSError as e:
            rv.problems.append(f"route log unreadable: {path}: {e}")
            continue
        if not is_live and datetime.fromtimestamp(st.st_mtime, timezone.utc) < cutoff:
            rv.files_skipped.append(path)
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                rv.files_read.append(path)
                for line in f:
                    m = _TS_RE.search(line)
                    if not m or m.group(1)[:19] < cutoff_text:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        rv.bad_lines += 1
                        continue
                    if not isinstance(ev, dict) or ev.get("event") not in COMPLETION_EVENTS:
                        continue
                    ts = _parse_ts(ev.get("ts", ""))
                    if ts is None or ts < cutoff:
                        continue
                    rv.total += 1
                    rv.by_event[ev["event"]] = rv.by_event.get(ev["event"], 0) + 1
                    prov = ev.get("provider") or ev.get("backend") or "-"   # embed events carry backend, not provider
                    rv.by_provider[prov] = rv.by_provider.get(prov, 0) + 1
                    cls = ev.get("classification") or "-"
                    rv.by_classification[cls] = rv.by_classification.get(cls, 0) + 1
                    status = ev.get("status")
                    if isinstance(status, int) and status >= 400:
                        rv.errors += 1
                    if ev.get("gpu_blocked"):
                        rv.gpu_blocked += 1
        except OSError as e:
            rv.problems.append(f"route log unreadable: {path}: {e}")
    return rv


def _top(d: dict, n: int = 5) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(d.items(), key=lambda kv: -kv[1])[:n]) or "-"


def format_tally(rv: RouteVolume) -> str:
    """Plain text (telegram_notifier sends without parse_mode; tags would show
    literally — the old digest's ``<b>`` did exactly that)."""
    head = f"Route volume ({rv.window_hours}h)"
    if rv.degraded and not rv.files_read:
        lines = [f"{head}: UNAVAILABLE"] + [f"  {p}" for p in rv.problems]
        return "\n".join(lines)
    lines = [
        f"{head}: {rv.total} events, {rv.errors} errors, {rv.gpu_blocked} GPU-blocked",
        f"  by event: {_top(rv.by_event)}",
        f"  by provider: {_top(rv.by_provider)}",
        f"  by classification: {_top(rv.by_classification)}",
    ]
    if rv.bad_lines:
        lines.append(f"  unparseable lines skipped: {rv.bad_lines}")
    for p in rv.problems:
        lines.append(f"  PARTIAL: {p}")
    return "\n".join(lines)


def tally_default(window_hours: int = 24) -> RouteVolume:
    """Digest entry point: HELM_LOG (env) or the canonical path, plus its .1."""
    primary = os.environ.get("HELM_LOG", DEFAULT_LOG_PATH)
    return tally(candidate_paths(primary), window_hours=window_hours)
