"""Unmistakable `📈 MNQ FUTURES · DEMO` Telegram HTML notifications.

Reads `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and optional `DASHBOARD_URL`
from environment variables, with an optional `.env` file fallback.
"""

from __future__ import annotations

import html
import json
import os
import urllib.request
from pathlib import Path
from typing import Any

BRAND_HEADER = "📈 <b>MNQ FUTURES · DEMO</b>"


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=False)


def _fmt_pts(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{float(val):,.2f}"


def _fmt_usd(val: float | None, *, signed: bool = False) -> str:
    if val is None:
        return "—"
    v = float(val)
    if signed:
        return f"${v:+,.2f}"
    return f"${v:,.2f}"


def load_telegram_credentials(env_path: Path | None = None) -> tuple[str, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id:
        return token, chat_id
    if env_path is not None and env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k == "TELEGRAM_BOT_TOKEN" and not token:
                token = v
            elif k == "TELEGRAM_CHAT_ID" and not chat_id:
                chat_id = v
    return token, chat_id


def send_telegram(
    text: str,
    *,
    enabled: bool = True,
    env_path: Path | None = None,
    dashboard_url: str | None = None,
    parse_mode: str = "HTML",
    timeout: int = 10,
) -> bool:
    if not enabled:
        return False
    token, chat_id = load_telegram_credentials(env_path)
    if not token or not chat_id:
        return False
    msg = text
    resolved_dashboard = (
        dashboard_url if dashboard_url is not None else os.environ.get("DASHBOARD_URL", "")
    ).strip()
    if resolved_dashboard and resolved_dashboard not in msg and parse_mode == "HTML":
        footer = f'\n\n🔗 <a href="{html.escape(resolved_dashboard, quote=True)}">Open MNQ Dashboard</a>'
        msg = msg[: 4000 - len(footer)] + footer
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body: dict[str, Any] = {
        "chat_id": chat_id,
        "text": msg[:4000],
        "disable_web_page_preview": True,
    }
    if parse_mode:
        body["parse_mode"] = parse_mode
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(32 * 1024).decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


def format_entry_alert(trade: dict[str, Any], *, is_limit: bool = False) -> str:
    direction = str(trade.get("direction") or "Long").upper()
    sym = _esc(trade.get("symbol") or "MNQ")
    qty = int(trade.get("qty") or 1)
    ver = trade.get("playbook_version", 1)
    setup = _esc(str(trade.get("setup_id") or "").replace("_", " ").title())
    status_tag = "📌 BRACKET ORDER PLACED" if is_limit else "🎯 FILLED"
    entry = trade.get("entry_price") or trade.get("planned_entry")
    return (
        f"{BRAND_HEADER}\n"
        f"{status_tag} — <b>{direction} {qty}× {sym}</b> (Playbook v{ver})\n\n"
        f"<b>Bracket Levels</b>\n"
        f"• Entry: <code>{_fmt_pts(entry)}</code>\n"
        f"• Stop Loss: <code>{_fmt_pts(trade.get('stop_price'))}</code>\n"
        f"• Profit Target: <code>{_fmt_pts(trade.get('target_price'))}</code>\n"
        f"• Planned Risk: {_fmt_usd(trade.get('planned_risk_usd'))} (incl. fees/slip)\n\n"
        f"<b>Setup ({setup})</b>\n"
        f"{_esc(str(trade.get('thesis') or '')[:320])}"
    )


def format_exit_alert(trade: dict[str, Any], *, day_pnl: float | None = None, equity: float | None = None) -> str:
    net_pnl = float(trade.get("net_pnl") or 0.0)
    r_mult = float(trade.get("r_multiple") or 0.0)
    icon = "🤑🟢" if net_pnl >= 0 else "😭🔴"
    direction = str(trade.get("direction") or "Long").upper()
    sym = _esc(trade.get("symbol") or "MNQ")
    qty = int(trade.get("qty") or 1)
    reason = _esc(str(trade.get("exit_reason") or "closed").replace("_", " ").title())
    lesson = str(trade.get("lesson_plain") or "").strip()

    lines = [
        BRAND_HEADER,
        f"{icon} <b>CLOSED {direction} {qty}× {sym}</b> — <i>{reason}</i>",
        "",
        f"• Entry → Exit: <code>{_fmt_pts(trade.get('entry_price'))}</code> → <code>{_fmt_pts(trade.get('exit_price'))}</code>",
        f"• Net P&amp;L: <b>{_fmt_usd(net_pnl, signed=True)}</b> ({r_mult:+.2f}R) · Fees: {_fmt_usd(trade.get('fees_usd'))}",
        f"• Excursion: MFE +{float(trade.get('mfe_pts') or 0.0):.2f} pts / MAE -{abs(float(trade.get('mae_pts') or 0.0)):.2f} pts",
    ]
    if day_pnl is not None and equity is not None:
        lines.append(f"• Day P&amp;L: <b>{_fmt_usd(day_pnl, signed=True)}</b> · Equity: <b>{_fmt_usd(equity)}</b>")
    if lesson:
        lines.extend(["", f"<b>Lesson</b>", _esc(lesson[:360])])
    return "\n".join(lines)


def format_safety_alert(title: str, reason: str, *, equity: float | None = None, day_pnl: float | None = None) -> str:
    lines = [
        BRAND_HEADER,
        f"🛑 <b>{_esc(title)}</b>",
        "",
        _esc(reason[:500]),
    ]
    if equity is not None or day_pnl is not None:
        lines.append("")
        if equity is not None:
            lines.append(f"• Demo Equity: <b>{_fmt_usd(equity)}</b>")
        if day_pnl is not None:
            lines.append(f"• Today's P&amp;L: <b>{_fmt_usd(day_pnl, signed=True)}</b>")
    return "\n".join(lines)


def format_morning_brief_alert(
    trade_date: str,
    brief: dict[str, Any],
    *,
    active_contract: str,
    playbook_version: int,
    session_note: str,
) -> str:
    bias = _esc(str(brief.get("macro_bias") or "neutral").title())
    vol = _esc(str(brief.get("volatility_regime") or "normal").replace("_", " ").title())
    summary = _esc(str(brief.get("summary_plain") or "")[:450])
    blackouts = brief.get("blackout_windows") or []
    lines = [
        BRAND_HEADER,
        f"☀️ <b>Pre-Market Macro Brief — {_esc(trade_date)}</b>",
        f"<i>Contract: {_esc(active_contract)} · Playbook v{playbook_version} · {_esc(session_note)}</i>",
        "",
        f"• Macro Bias: <b>{bias}</b> · Expected Vol: <b>{vol}</b>",
        "",
        summary,
    ]
    if blackouts:
        lines.extend(["", "<b>Tier-1 Blackout Windows (ET)</b>"])
        for w in blackouts[:6]:
            t_str = str(w.get("event_time_et") or "")[11:16]
            lines.append(f"• <code>{t_str} ET</code> — {_esc(w.get('event_name', 'Event'))}")
    else:
        lines.extend(["", "• No Tier-1 US macro blackout windows scheduled today."])
    return "\n".join(lines)


def format_eod_alert(
    trade_date: str,
    *,
    day_pnl: float,
    equity: float,
    trades_count: int,
    wins: int,
    losses: int,
    playbook_version: int,
    summary_plain: str,
    evolved_changelog: str | None = None,
) -> str:
    icon = "🤑🟢" if day_pnl > 0 else ("😭🔴" if day_pnl < 0 else "📊")
    wr = f"{(wins / trades_count) * 100:.0f}%" if trades_count > 0 else "—"
    lines = [
        BRAND_HEADER,
        f"{icon} <b>End-of-Day Summary — {_esc(trade_date)}</b>",
        "",
        f"• Day Net P&amp;L: <b>{_fmt_usd(day_pnl, signed=True)}</b> (vs -$250 limit)",
        f"• Demo Equity: <b>{_fmt_usd(equity)}</b> (baseline $5,000.00)",
        f"• Trades: {trades_count} ({wins}W / {losses}L · Win Rate {wr}) · Active Playbook v{playbook_version}",
        "",
        _esc(summary_plain[:450]),
    ]
    if evolved_changelog:
        lines.extend(["", f"🧠 <b>Playbook Evolved → v{playbook_version}</b>", _esc(evolved_changelog[:360])])
    return "\n".join(lines)
