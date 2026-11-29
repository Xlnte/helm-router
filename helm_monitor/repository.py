"""
HELM Monitor — SQLite repository.
All database access goes through this module.
Thread-safe via per-call connections (sqlite3 handles its own locking).
"""

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import cfg
from .models import OpenRouterUsageRecord, DailyState

_init_lock = threading.Lock()
_initialized = False


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    """Create tables and indexes if they don't exist."""
    global _initialized
    with _init_lock:
        if _initialized:
            return
        Path(cfg.db_path).parent.mkdir(parents=True, exist_ok=True)
        sql_path = Path(__file__).parent.parent / "sql" / "001_create_tables.sql"
        conn = _connect()
        try:
            conn.executescript(sql_path.read_text())
            conn.commit()
        finally:
            conn.close()
        _initialized = True


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_today_state(create: bool = True) -> DailyState:
    """Get today's daily state row; create it unless ``create=False``.

    ``create=False`` is for read surfaces (/helm status, the nightly digest):
    a status read must not need write access. HELM-258: the digest, running as
    <service-user> against a 0646 <operator>-owned DB, died here on the INSERT with
    "attempt to write a readonly database" and posted the traceback to TG.
    """
    init_db()
    today = _today_utc()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM or_daily_state WHERE spend_date = ?", (today,)
        ).fetchone()
        if row:
            return DailyState(
                spend_date=row["spend_date"],
                total_spend_usd=row["total_spend_usd"],
                next_alert_usd=row["next_alert_usd"],
                total_requests=row["total_requests"],
                web_search_enabled_requests=row["web_search_enabled_requests"],
                web_search_invoked_requests=row["web_search_invoked_requests"],
                total_prompt_tokens=row["total_prompt_tokens"],
                total_completion_tokens=row["total_completion_tokens"],
                total_tokens=row["total_tokens"],
                credits_remaining_usd=row["credits_remaining_usd"],
                updated_at=row["updated_at"] or "",
            )
        if not create:
            return DailyState(spend_date=today)
        # Initialize new day
        conn.execute(
            "INSERT INTO or_daily_state (spend_date, updated_at) VALUES (?, ?)",
            (today, _now_utc()),
        )
        conn.commit()
        return DailyState(spend_date=today, updated_at=_now_utc())
    finally:
        conn.close()


def db_write_check() -> Optional[str]:
    """Return None if this process can write the monitor DB, else the reason.

    A zero-row ``UPDATE ... WHERE 0`` inside an explicit transaction: SQLite
    still opens the write transaction, and on a file it could only open
    read-only (owner/mode, HELM-258) that raises "attempt to write a readonly
    database". (``BEGIN IMMEDIATE`` alone is NOT enough — in WAL mode the
    RESERVED lock lives in the -shm index and succeeds on a read-only file;
    measured 20261018.) Rolled back at once; no row changes, nothing in the WAL.
    Five-point fail-open rule, point 2: the caller gets a distinguishable
    failure string, never a silent $0.00.
    """
    try:
        init_db()
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE or_daily_state SET updated_at = updated_at WHERE 0")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
        return None
    except sqlite3.Error as e:
        return f"{type(e).__name__}: {e}"


def upsert_today_state(state: DailyState) -> None:
    """Write back the daily state after spend_tracker updates it."""
    init_db()
    conn = _connect()
    try:
        conn.execute("""
            INSERT INTO or_daily_state
                (spend_date, total_spend_usd, next_alert_usd, total_requests,
                 web_search_enabled_requests, web_search_invoked_requests,
                 total_prompt_tokens, total_completion_tokens, total_tokens,
                 credits_remaining_usd, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(spend_date) DO UPDATE SET
                total_spend_usd = excluded.total_spend_usd,
                next_alert_usd = excluded.next_alert_usd,
                total_requests = excluded.total_requests,
                web_search_enabled_requests = excluded.web_search_enabled_requests,
                web_search_invoked_requests = excluded.web_search_invoked_requests,
                total_prompt_tokens = excluded.total_prompt_tokens,
                total_completion_tokens = excluded.total_completion_tokens,
                total_tokens = excluded.total_tokens,
                credits_remaining_usd = excluded.credits_remaining_usd,
                updated_at = excluded.updated_at
        """, (
            state.spend_date, state.total_spend_usd, state.next_alert_usd,
            state.total_requests, state.web_search_enabled_requests,
            state.web_search_invoked_requests, state.total_prompt_tokens,
            state.total_completion_tokens, state.total_tokens,
            state.credits_remaining_usd, _now_utc(),
        ))
        conn.commit()
    finally:
        conn.close()


def insert_request_log(record: OpenRouterUsageRecord) -> int:
    """Insert a request log row. Returns the row id."""
    init_db()
    conn = _connect()
    try:
        cur = conn.execute("""
            INSERT INTO or_request_log
                (ts, agent_name, tg_chat_id, tg_chat_name, tg_user,
                 model_name, provider, endpoint, generation_id, route_level,
                 web_search_enabled, web_search_invoked, web_search_requests,
                 prompt_tokens, completion_tokens, total_tokens,
                 cost_usd, cost_source, cached, success, error_text, prompt_preview)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            record.ts, record.agent_name, record.tg_chat_id, record.tg_chat_name,
            record.tg_user, record.model_name, record.provider, record.endpoint,
            record.generation_id, record.route_level,
            int(record.web_search_enabled), int(record.web_search_invoked),
            record.web_search_requests,
            record.prompt_tokens, record.completion_tokens, record.total_tokens,
            record.cost_usd, record.cost_source, int(record.cached),
            int(record.success), record.error_text, record.prompt_preview,
        ))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def insert_alert_log(threshold_usd: float, total_spend_usd: float,
                     request_id: int, telegram_message_id: Optional[str] = None) -> None:
    """Log a spend threshold alert."""
    init_db()
    today = _today_utc()
    conn = _connect()
    try:
        conn.execute("""
            INSERT INTO or_alert_log
                (ts, spend_date, threshold_usd, total_spend_usd,
                 triggering_request_id, telegram_message_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (_now_utc(), today, threshold_usd, total_spend_usd,
              request_id, telegram_message_id))
        conn.commit()
    finally:
        conn.close()


def get_top_spend_contributors(date: Optional[str] = None, limit: int = 3) -> list:
    """Return [(agent_name, total_cost), ...] for the given date."""
    init_db()
    date = date or _today_utc()
    conn = _connect()
    try:
        rows = conn.execute("""
            SELECT agent_name, SUM(cost_usd) as total
            FROM or_request_log
            WHERE substr(ts, 1, 10) = ?
              AND agent_name IS NOT NULL
            GROUP BY agent_name
            ORDER BY total DESC
            LIMIT ?
        """, (date, limit)).fetchall()
        return [(r["agent_name"], r["total"]) for r in rows]
    finally:
        conn.close()


def get_last_request(date: Optional[str] = None) -> Optional[dict]:
    """Return the most recent request log entry for the given date."""
    init_db()
    date = date or _today_utc()
    conn = _connect()
    try:
        row = conn.execute("""
            SELECT * FROM or_request_log
            WHERE substr(ts, 1, 10) = ?
            ORDER BY id DESC LIMIT 1
        """, (date,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_today_request_count() -> int:
    init_db()
    conn = _connect()
    try:
        row = conn.execute("""
            SELECT COUNT(*) as cnt FROM or_request_log
            WHERE substr(ts, 1, 10) = ?
        """, (_today_utc(),)).fetchone()
        return row["cnt"] if row else 0
    finally:
        conn.close()


def get_today_web_search_counts() -> dict:
    init_db()
    conn = _connect()
    try:
        row = conn.execute("""
            SELECT
                SUM(web_search_enabled) as enabled,
                SUM(web_search_invoked) as invoked,
                SUM(web_search_requests) as requests
            FROM or_request_log
            WHERE substr(ts, 1, 10) = ?
        """, (_today_utc(),)).fetchone()
        return {
            "enabled": row["enabled"] or 0,
            "invoked": row["invoked"] or 0,
            "requests": row["requests"] or 0,
        } if row else {"enabled": 0, "invoked": 0, "requests": 0}
    finally:
        conn.close()


def get_today_total_spend() -> float:
    init_db()
    conn = _connect()
    try:
        row = conn.execute("""
            SELECT SUM(cost_usd) as total FROM or_request_log
            WHERE substr(ts, 1, 10) = ?
        """, (_today_utc(),)).fetchone()
        return row["total"] or 0.0 if row else 0.0
    finally:
        conn.close()


def update_credits_remaining(credits: float) -> None:
    init_db()
    today = _today_utc()
    conn = _connect()
    try:
        conn.execute("""
            UPDATE or_daily_state
            SET credits_remaining_usd = ?, updated_at = ?
            WHERE spend_date = ?
        """, (credits, _now_utc(), today))
        conn.commit()
    finally:
        conn.close()
