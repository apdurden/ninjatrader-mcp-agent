"""Quantitative performance analytics and trade feedback for Gemini self-improvement."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any


def _aggregate_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_pnl": 0.0,
            "gross_pnl": 0.0,
            "fees_usd": 0.0,
            "avg_net_pnl": 0.0,
            "avg_r": 0.0,
            "profit_factor": None,
            "avg_mae_pts": 0.0,
            "avg_mfe_pts": 0.0,
        }
    wins = [r for r in rows if float(r.get("net_pnl") or 0.0) > 0]
    losses = [r for r in rows if float(r.get("net_pnl") or 0.0) <= 0]
    net_total = sum(float(r.get("net_pnl") or 0.0) for r in rows)
    gross_total = sum(float(r.get("gross_pnl") or 0.0) for r in rows)
    fees_total = sum(float(r.get("fees_usd") or 0.0) for r in rows)
    avg_r = sum(float(r.get("r_multiple") or 0.0) for r in rows) / n
    gross_wins = sum(float(r.get("net_pnl") or 0.0) for r in wins)
    gross_losses = abs(sum(float(r.get("net_pnl") or 0.0) for r in losses))
    pf = round(gross_wins / gross_losses, 2) if gross_losses > 0 else (99.0 if gross_wins > 0 else None)

    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins) / n) * 100.0, 1),
        "net_pnl": round(net_total, 2),
        "gross_pnl": round(gross_total, 2),
        "fees_usd": round(fees_total, 2),
        "avg_net_pnl": round(net_total / n, 2),
        "avg_r": round(avg_r, 3),
        "profit_factor": pf,
        "avg_mae_pts": round(sum(abs(float(r.get("mae_pts") or 0.0)) for r in rows) / n, 2),
        "avg_mfe_pts": round(sum(max(0.0, float(r.get("mfe_pts") or 0.0)) for r in rows) / n, 2),
    }


def _group_stats(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        label = str(r.get(key) if r.get(key) is not None else "unknown")
        buckets[label].append(r)
    return {k: _aggregate_bucket(v) for k, v in sorted(buckets.items())}


def build_performance_report(con: sqlite3.Connection, *, recent_limit: int = 12) -> dict[str, Any]:
    """Build structured breakdowns by version, setup, direction, session, and MAE/MFE."""
    rows = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM trades WHERE status = 'closed' ORDER BY closed_at DESC, id DESC"
        ).fetchall()
    ]
    overall = _aggregate_bucket(rows)
    recent_lessons = [
        {
            "trade_id": r["id"],
            "date": r["trade_date"],
            "version": f"v{r['playbook_version']}",
            "setup": r["setup_id"],
            "direction": r["direction"],
            "session": r["session_bucket"],
            "net_pnl": round(float(r["net_pnl"] or 0.0), 2),
            "r_multiple": round(float(r["r_multiple"] or 0.0), 2),
            "mae_pts": round(abs(float(r["mae_pts"] or 0.0)), 2),
            "mfe_pts": round(max(0.0, float(r["mfe_pts"] or 0.0)), 2),
            "exit_reason": r["exit_reason"],
            "lesson": r["lesson_plain"] or "",
        }
        for r in rows[:recent_limit]
    ]

    return {
        "overall": overall,
        "by_playbook_version": _group_stats(rows, "playbook_version"),
        "by_setup": _group_stats(rows, "setup_id"),
        "by_direction": _group_stats(rows, "direction"),
        "by_session_bucket": _group_stats(rows, "session_bucket"),
        "by_volatility_regime": _group_stats(rows, "volatility_regime"),
        "recent_lessons": recent_lessons,
    }
