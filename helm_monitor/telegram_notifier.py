"""
HELM Monitor — Telegram notifier.
Sends messages to the President TG group via Telegram Bot API.
Uses urllib (stdlib) to match HELM's no-external-deps pattern.
"""

import json
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional

from .config import cfg


def send(chat_id: str, text: str) -> Optional[str]:
    """Send a message to a Telegram chat. Returns message_id on success, None on failure."""
    token = cfg.telegram_bot_token
    if not token:
        _log("telegram_notifier: no bot token configured")
        return None
    if not chat_id:
        # HELM-320: the target chat id is operator config (HELM_PRESIDENT_TG_CHAT_ID), never a repo
        # literal. Distinguishable failure: logged, None returned, the caller exits nonzero.
        _log("telegram_notifier: no chat id configured (HELM_PRESIDENT_TG_CHAT_ID)")
        return None

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # Plain text per spec — which means OMITTING parse_mode entirely. Sending
    # "parse_mode": null gets HTTP 400 "unsupported parse_mode" from the Bot API; that latent
    # bug was masked for months by the missing token (HELM-127): the notifier bailed at the
    # token check before ever reaching the request, so no send this code path made had ever
    # actually succeeded until 2026-09-01.
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
    }).encode()

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
    )

    # Try once, retry once on failure
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read() or b"{}")
                result = body.get("result", {})
                msg_id = str(result.get("message_id", ""))
                return msg_id if msg_id else None
        except (urllib.error.URLError, urllib.error.HTTPError, Exception) as e:
            if attempt == 0:
                _log(f"telegram_notifier: attempt 1 failed: {e}, retrying")
                continue
            _log(f"telegram_notifier: attempt 2 failed: {e}, giving up")
            return None
    return None


def send_president_group(text: str) -> Optional[str]:
    """Send to the configured President TG group."""
    return send(cfg.president_tg_chat_id, text)


def _log(msg: str) -> None:
    """Minimal logging to stdout (picked up by HELM's log)."""
    import sys
    print(f"[helm_monitor] {msg}", file=sys.stderr, flush=True)
