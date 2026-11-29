"""
HELM Monitor — configuration loader.
Loads from <install dir>/.env (HELM_MONITOR_ENV_FILE) and environment variables.
All config access goes through this module.
"""

import os
from pathlib import Path

# HELM-494 L3: defaults live under the install directory (the parent of helm_monitor/), not a fixed path.
_HELM_HOME = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = str(_HELM_HOME / "data" / "helm_monitoring.sqlite3")
_ENV_FILE = Path(os.environ.get("HELM_MONITOR_ENV_FILE") or (_HELM_HOME / ".env"))  # HELM-320: env-driven
_loaded = False


def _load_env_file():
    """Load .env file into os.environ (does not override existing vars)."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    if not _ENV_FILE.exists():
        return
    with open(_ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


def _get(key: str, default: str = "") -> str:
    _load_env_file()
    return os.environ.get(key, default)


# --- Required ---
DB_PATH = property(lambda self: _get("HELM_DB_PATH", _DEFAULT_DB_PATH))
PRESIDENT_TG_CHAT_ID = property(lambda self: _get("HELM_PRESIDENT_TG_CHAT_ID", ""))
ALERT_INCREMENT_USD = property(lambda self: float(_get("HELM_OR_ALERT_INCREMENT_USD", "5")))


class Config:
    """Typed config singleton."""

    @property
    def db_path(self) -> str:
        return _get("HELM_DB_PATH", _DEFAULT_DB_PATH)

    @property
    def president_tg_chat_id(self) -> str:
        return _get("HELM_PRESIDENT_TG_CHAT_ID", "")

    @property
    def alert_increment_usd(self) -> float:
        return float(_get("HELM_OR_ALERT_INCREMENT_USD", "5"))

    @property
    def openrouter_api_key(self) -> str:
        # HELM-170 (20260924): environment only. The former fallback read
        # <old-home>/.openclaw/.env, tying HELM to OpenClaw's home (INFRA-403 H6);
        # helm-proxy.service now loads <secrets-dir>/helm-proxy.env.
        return _get("OPENROUTER_API_KEY", "")

    @property
    def telegram_bot_token(self) -> str:
        # HELM-170: environment only. The removed <old-home>/.openclaw/.env fallback
        # looked for TELEGRAM_BOT_TOKEN, a key that file never carried — dead code.
        return _get("TELEGRAM_BOT_TOKEN", "")

    @property
    def openrouter_management_key(self) -> str:
        return _get("OPENROUTER_MANAGEMENT_KEY", "")

    # Future knobs — defined, not enforced
    @property
    def daily_budget_usd(self) -> float:
        v = _get("HELM_OR_DAILY_BUDGET_USD", "")
        return float(v) if v else 0.0

    @property
    def web_search_daily_budget_usd(self) -> float:
        v = _get("HELM_OR_WEB_SEARCH_DAILY_BUDGET_USD", "")
        return float(v) if v else 0.0


cfg = Config()
