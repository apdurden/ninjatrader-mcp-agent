"""Compact indexed SQLite persistence and timed lock helper for the MNQ agent."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .file_lock import FileLockTimeoutError, exclusive_file_lock

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS playbook_versions (
    version INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    parent_version INTEGER,
    summary TEXT NOT NULL,
    changelog TEXT NOT NULL,
    playbook_json TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS morning_briefs (
    trade_date TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    macro_bias TEXT NOT NULL,
    volatility_regime TEXT NOT NULL,
    summary_plain TEXT NOT NULL,
    key_events_json TEXT NOT NULL,
    blackout_windows_json TEXT NOT NULL,
    rss_headlines_json TEXT NOT NULL,
    model TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    playbook_version INTEGER NOT NULL,
    setup_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    decision TEXT NOT NULL,
    confidence TEXT,
    entry_price REAL,
    stop_price REAL,
    target_price REAL,
    qty INTEGER,
    risk_usd REAL,
    net_rr REAL,
    thesis TEXT NOT NULL,
    counterthesis TEXT,
    rejection_reason TEXT,
    features_json TEXT NOT NULL,
    latency_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ai_decisions_date ON ai_decisions(trade_date, created_at);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    playbook_version INTEGER NOT NULL,
    setup_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    qty INTEGER NOT NULL,
    status TEXT NOT NULL,
    entry_order_id INTEGER,
    broker_strategy_id INTEGER,
    planned_entry REAL,
    entry_price REAL,
    stop_price REAL NOT NULL,
    target_price REAL NOT NULL,
    exit_price REAL,
    exit_reason TEXT,
    opened_at TEXT NOT NULL,
    filled_at TEXT,
    closed_at TEXT,
    gross_pnl REAL,
    fees_usd REAL,
    net_pnl REAL,
    planned_risk_usd REAL,
    r_multiple REAL,
    mae_pts REAL DEFAULT 0.0,
    mfe_pts REAL DEFAULT 0.0,
    mae_usd REAL DEFAULT 0.0,
    mfe_usd REAL DEFAULT 0.0,
    session_bucket TEXT,
    atr_5m REAL,
    vwap_dist_pts REAL,
    ema_slope REAL,
    volatility_regime TEXT,
    vol_delta_ratio REAL,
    thesis TEXT NOT NULL,
    lesson_plain TEXT,
    features_json TEXT NOT NULL,
    decision_id INTEGER REFERENCES ai_decisions(id)
);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(trade_date);
CREATE INDEX IF NOT EXISTS idx_trades_setup ON trades(playbook_version, setup_id, direction);

CREATE TABLE IF NOT EXISTS daily_pnl (
    trade_date TEXT PRIMARY KEY,
    starting_equity REAL NOT NULL,
    ending_equity REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl REAL NOT NULL DEFAULT 0.0,
    fees_usd REAL NOT NULL DEFAULT 0.0,
    net_pnl REAL NOT NULL DEFAULT 0.0,
    trades_count INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    max_intraday_drawdown REAL NOT NULL DEFAULT 0.0,
    locked_out INTEGER NOT NULL DEFAULT 0,
    eod_summary_plain TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@contextlib.contextmanager
def file_lock(lock_path: Path, wait_seconds: float = 10.0) -> Iterator[bool]:
    """Timed non-blocking poll around `exclusive_file_lock` so timers never collide silently."""
    ctx = exclusive_file_lock(lock_path, timeout_seconds=max(0.0, wait_seconds))
    try:
        ctx.__enter__()
    except FileLockTimeoutError:
        yield False
        return
    try:
        yield True
    except BaseException as exc:
        if not ctx.__exit__(type(exc), exc, exc.__traceback__):
            raise
    else:
        ctx.__exit__(None, None, None)


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 5000")
    return con


def init_db(db_path: Path) -> sqlite3.Connection:
    con = connect(db_path)
    con.executescript(SCHEMA_SQL)
    con.commit()
    return con


def get_state(con: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_state(con: sqlite3.Connection, key: str, value: Any) -> None:
    con.execute(
        """
        INSERT INTO bot_state(key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, str(value), utc_now_iso()),
    )
    con.commit()


def get_all_state(con: sqlite3.Connection) -> dict[str, str]:
    rows = con.execute("SELECT key, value FROM bot_state").fetchall()
    return {str(r["key"]): str(r["value"]) for r in rows}


def log_event(
    con: sqlite3.Connection,
    event_type: str,
    message: str,
    *,
    severity: str = "info",
    details: dict[str, Any] | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO events(created_at, event_type, severity, message, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (utc_now_iso(), event_type, severity, message, json.dumps(details or {}, separators=(",", ":"))),
    )
    con.commit()
    return int(cur.lastrowid)


def record_playbook_version(
    con: sqlite3.Connection,
    *,
    version: int,
    parent_version: int | None,
    summary: str,
    changelog: str,
    playbook: dict[str, Any],
    make_active: bool = True,
) -> None:
    if make_active:
        con.execute("UPDATE playbook_versions SET active = 0")
    con.execute(
        """
        INSERT INTO playbook_versions(version, created_at, parent_version, summary, changelog, playbook_json, active)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(version) DO UPDATE SET
            summary = excluded.summary,
            changelog = excluded.changelog,
            playbook_json = excluded.playbook_json,
            active = excluded.active
        """,
        (
            version,
            utc_now_iso(),
            parent_version,
            summary,
            changelog,
            json.dumps(playbook, indent=2, sort_keys=True),
            1 if make_active else 0,
        ),
    )
    if make_active:
        set_state(con, "active_playbook_version", version)
    else:
        con.commit()


def save_morning_brief(
    con: sqlite3.Connection,
    *,
    trade_date: str,
    macro_bias: str,
    volatility_regime: str,
    summary_plain: str,
    key_events: list[dict[str, Any]],
    blackout_windows: list[dict[str, Any]],
    rss_headlines: list[dict[str, Any]],
    model: str,
) -> None:
    con.execute(
        """
        INSERT INTO morning_briefs(
            trade_date, created_at, macro_bias, volatility_regime, summary_plain,
            key_events_json, blackout_windows_json, rss_headlines_json, model
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date) DO UPDATE SET
            created_at = excluded.created_at,
            macro_bias = excluded.macro_bias,
            volatility_regime = excluded.volatility_regime,
            summary_plain = excluded.summary_plain,
            key_events_json = excluded.key_events_json,
            blackout_windows_json = excluded.blackout_windows_json,
            rss_headlines_json = excluded.rss_headlines_json,
            model = excluded.model
        """,
        (
            trade_date,
            utc_now_iso(),
            macro_bias,
            volatility_regime,
            summary_plain,
            json.dumps(key_events, separators=(",", ":")),
            json.dumps(blackout_windows, separators=(",", ":")),
            json.dumps(rss_headlines, separators=(",", ":")),
            model,
        ),
    )
    set_state(con, "last_morning_brief_date", trade_date)


def get_morning_brief(con: sqlite3.Connection, trade_date: str) -> dict[str, Any] | None:
    row = con.execute("SELECT * FROM morning_briefs WHERE trade_date = ?", (trade_date,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["key_events"] = json.loads(d.pop("key_events_json") or "[]")
    d["blackout_windows"] = json.loads(d.pop("blackout_windows_json") or "[]")
    d["rss_headlines"] = json.loads(d.pop("rss_headlines_json") or "[]")
    return d


def record_ai_decision(
    con: sqlite3.Connection,
    *,
    trade_date: str,
    symbol: str,
    playbook_version: int,
    setup_id: str,
    direction: str,
    decision: str,
    confidence: str | None,
    entry_price: float | None,
    stop_price: float | None,
    target_price: float | None,
    qty: int | None,
    risk_usd: float | None,
    net_rr: float | None,
    thesis: str,
    counterthesis: str | None,
    rejection_reason: str | None,
    features: dict[str, Any],
    latency_ms: int | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO ai_decisions(
            created_at, trade_date, symbol, playbook_version, setup_id, direction,
            decision, confidence, entry_price, stop_price, target_price, qty,
            risk_usd, net_rr, thesis, counterthesis, rejection_reason,
            features_json, latency_ms
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            utc_now_iso(),
            trade_date,
            symbol,
            playbook_version,
            setup_id,
            direction,
            decision,
            confidence,
            entry_price,
            stop_price,
            target_price,
            qty,
            risk_usd,
            net_rr,
            thesis,
            counterthesis,
            rejection_reason,
            json.dumps(features, separators=(",", ":")),
            latency_ms,
        ),
    )
    con.commit()
    return int(cur.lastrowid)


def count_ai_evals_today(con: sqlite3.Connection, trade_date: str) -> int:
    """Count non-error AI evaluations today (crashed calls never burn daily quota)."""
    row = con.execute(
        "SELECT COUNT(*) AS c FROM ai_decisions WHERE trade_date = ? AND decision != 'error'",
        (trade_date,),
    ).fetchone()
    return int(row["c"]) if row else 0


def insert_trade(con: sqlite3.Connection, record: dict[str, Any]) -> int:
    cols = [
        "trade_date", "symbol", "playbook_version", "setup_id", "direction", "qty",
        "status", "entry_order_id", "broker_strategy_id", "planned_entry", "entry_price",
        "stop_price", "target_price", "opened_at", "filled_at", "planned_risk_usd",
        "session_bucket", "atr_5m", "vwap_dist_pts", "ema_slope", "volatility_regime",
        "vol_delta_ratio", "thesis", "features_json", "decision_id",
    ]
    values = [record.get(c) for c in cols]
    placeholders = ", ".join("?" for _ in cols)
    cur = con.execute(f"INSERT INTO trades({', '.join(cols)}) VALUES ({placeholders})", values)
    con.commit()
    return int(cur.lastrowid)


def update_trade(con: sqlite3.Connection, trade_id: int, updates: dict[str, Any]) -> None:
    if not updates:
        return
    assigns = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [trade_id]
    con.execute(f"UPDATE trades SET {assigns} WHERE id = ?", vals)
    con.commit()


def get_active_trades(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT * FROM trades WHERE status IN ('working', 'open') ORDER BY id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def get_closed_trades(
    con: sqlite3.Connection,
    *,
    limit: int | None = None,
    trade_date: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM trades WHERE status = 'closed'"
    params: list[Any] = []
    if trade_date:
        sql += " AND trade_date = ?"
        params.append(trade_date)
    sql += " ORDER BY closed_at DESC, id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = con.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def upsert_daily_pnl(
    con: sqlite3.Connection,
    *,
    trade_date: str,
    starting_equity: float,
    ending_equity: float,
    realized_pnl: float,
    unrealized_pnl: float,
    fees_usd: float,
    net_pnl: float,
    trades_count: int,
    wins: int,
    losses: int,
    max_intraday_drawdown: float,
    locked_out: bool,
    eod_summary_plain: str | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO daily_pnl(
            trade_date, starting_equity, ending_equity, realized_pnl, unrealized_pnl,
            fees_usd, net_pnl, trades_count, wins, losses, max_intraday_drawdown,
            locked_out, eod_summary_plain, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date) DO UPDATE SET
            ending_equity = excluded.ending_equity,
            realized_pnl = excluded.realized_pnl,
            unrealized_pnl = excluded.unrealized_pnl,
            fees_usd = excluded.fees_usd,
            net_pnl = excluded.net_pnl,
            trades_count = excluded.trades_count,
            wins = excluded.wins,
            losses = excluded.losses,
            max_intraday_drawdown = MIN(daily_pnl.max_intraday_drawdown, excluded.max_intraday_drawdown),
            locked_out = MAX(daily_pnl.locked_out, excluded.locked_out),
            eod_summary_plain = COALESCE(excluded.eod_summary_plain, daily_pnl.eod_summary_plain),
            updated_at = excluded.updated_at
        """,
        (
            trade_date,
            starting_equity,
            ending_equity,
            realized_pnl,
            unrealized_pnl,
            fees_usd,
            net_pnl,
            trades_count,
            wins,
            losses,
            max_intraday_drawdown,
            1 if locked_out else 0,
            eod_summary_plain,
            utc_now_iso(),
        ),
    )
    con.commit()
