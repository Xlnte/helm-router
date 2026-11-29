"""Refused-query audit (operator Q2 20261101). Plaintext query text of REFUSED queries only, kept
locally for B0-B2 tuning: mode 0600, never written for passed queries, never leaves the box,
pruned to ``retention_days`` (hourly at most). route.jsonl keeps hashes only."""
from __future__ import annotations

import json
import os
import time

from .outbound import redact

# HELM-322 FIX-NOW-1: for these reasons the matched text IS the secret/PII; it is masked before
# write (INFRA-367 class: a live credential in a file agents read). No spans => the whole query.
_MASKED_REASONS = ("secret_pattern", "pii_pattern")

_last_prune: dict = {}


def write_refusal(ctx, *, agent_id: str, stage: str, reason: str, q: str, request_id: str,
                  spans: tuple = ()) -> bool:
    """True when written. Failure is logged + counted, never raised (the refusal still returns)."""
    path = str((ctx.cfg.refused_audit or {}).get("plaintext_file") or "")
    if not path:
        return False
    if reason in _MASKED_REASONS:
        q = redact(q, spans, reason) if spans else f"[REDACTED:{reason}]"
    try:
        line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "agent_id": agent_id,
                           "stage": stage, "reason": reason, "request_id": request_id, "q": q}) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        _prune(ctx, path)
        return True
    except OSError as exc:
        ctx.counters.inc("search_refused_audit_failed_total")
        ctx.log_line({"event": "search_refused_audit_failed", "error": f"{type(exc).__name__}: {exc}"})
        return False


def _prune(ctx, path: str) -> None:
    now = time.time()
    if now - _last_prune.get(path, 0) < 3600:
        return
    _last_prune[path] = now
    try:
        days = float((ctx.cfg.refused_audit or {}).get("retention_days") or 14)
    except (TypeError, ValueError):
        days = 14.0
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * 86400))
    with open(path, encoding="utf-8") as f:
        keep = [ln for ln in f if not ln.startswith('{"ts": "') or ln[8:28] >= cutoff]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.writelines(keep)
    os.replace(tmp, path)
