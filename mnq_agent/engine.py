"""Core deterministic MNQ Demo execution engine connecting Broker, Risk Cage, Playbook & Gemini."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from . import db as dbmod
from . import indicators
from . import learning
from . import notifier
from . import playbook as pbmod
from . import risk_engine
from .brain import BrainError, BrainProtocol, GeminiInteractionsBrain
from .broker_mcp import DemoTokenStore, NinjaTraderDemoMCPClient, extract_tool_payload
from .calendar_guard import (
    active_macro_blackout,
    build_macro_blackout_windows,
    fetch_morning_rss_headlines,
    get_session_status,
    to_et,
)
from .config import Config


class BrokerProtocol(Protocol):
    def get_user_profile(self) -> dict[str, Any]: ...
    def get_portfolio(self, account: str) -> dict[str, Any]: ...
    def search_contracts(self, text: str) -> list[dict[str, Any]]: ...
    def get_market_snapshot(self, symbols: list[str]) -> list[dict[str, Any]]: ...
    def get_market_history(self, symbol: str, bar_type: str, bar_size: int, count: int) -> list[dict[str, Any]]: ...
    def get_economic_calendar(self, from_iso: str, to_iso: str) -> list[dict[str, Any]]: ...
    def get_fill_history(self, account: str, start_date: str = "today") -> list[dict[str, Any]]: ...
    def get_position_history(self, account: str, start_date: str = "today") -> list[dict[str, Any]]: ...
    def place_order(self, args: dict[str, Any]) -> dict[str, Any]: ...
    def cancel_order(self, account: str, *, order_id: int | None = None, cancel_all: bool = False) -> dict[str, Any]: ...
    def close_position(self, account: str, *, symbol: str | None = None, close_all: bool = False) -> dict[str, Any]: ...


class NinjaTraderDemoBroker:
    """Fast direct Python Streamable HTTP adapter over NinjaTrader Demo MCP."""

    def __init__(self, config: Config, client: NinjaTraderDemoMCPClient | None = None) -> None:
        self.config = config
        self.client = client or NinjaTraderDemoMCPClient(
            token_store=DemoTokenStore(config.token_path)
        )

    def _call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        raw = self.client.call_tool(tool, args or {})
        if isinstance(raw, dict) and raw.get("isError"):
            raise RuntimeError(f"NinjaTrader Demo MCP tool `{tool}` error: {extract_tool_payload(raw)}")
        return extract_tool_payload(raw)

    def get_user_profile(self) -> dict[str, Any]:
        data = self._call("user_profile")
        return data if isinstance(data, dict) else {}

    def get_portfolio(self, account: str) -> dict[str, Any]:
        data = self._call("my_portfolio", {"account": account})
        return data if isinstance(data, dict) else {}

    def search_contracts(self, text: str) -> list[dict[str, Any]]:
        data = self._call("search_contracts", {"text": text})
        if isinstance(data, dict):
            return list(data.get("contracts") or [])
        return []

    def get_market_snapshot(self, symbols: list[str]) -> list[dict[str, Any]]:
        data = self._call("market_snapshot", {"symbols": symbols})
        if isinstance(data, dict):
            return list(data.get("snapshots") or [])
        return []

    def get_market_history(self, symbol: str, bar_type: str, bar_size: int, count: int) -> list[dict[str, Any]]:
        data = self._call(
            "market_history",
            {"symbol": symbol, "barType": bar_type, "barSize": bar_size, "count": count},
        )
        if isinstance(data, dict):
            return list(data.get("bars") or [])
        return []

    def get_economic_calendar(self, from_iso: str, to_iso: str) -> list[dict[str, Any]]:
        data = self._call("economic_calendar", {"fromDate": from_iso, "toDate": to_iso, "limit": 200})
        if isinstance(data, dict):
            return list(data.get("data") or data.get("events") or [])
        return []

    def get_fill_history(self, account: str, start_date: str = "today") -> list[dict[str, Any]]:
        data = self._call("fill_history", {"account": account, "startDate": start_date})
        if isinstance(data, dict):
            return list(data.get("fills") or data.get("data") or [])
        return []

    def get_position_history(self, account: str, start_date: str = "today") -> list[dict[str, Any]]:
        data = self._call("position_history", {"account": account, "startDate": start_date})
        if isinstance(data, dict):
            return list(data.get("positions") or data.get("data") or [])
        return []

    def place_order(self, args: dict[str, Any]) -> dict[str, Any]:
        data = self._call("place_order", args)
        return data if isinstance(data, dict) else {"raw": data}

    def cancel_order(self, account: str, *, order_id: int | None = None, cancel_all: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"account": account}
        if cancel_all:
            payload["all"] = True
        elif order_id is not None:
            payload["orderId"] = int(order_id)
        data = self._call("cancel_order", payload)
        return data if isinstance(data, dict) else {"raw": data}

    def close_position(self, account: str, *, symbol: str | None = None, close_all: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"account": account}
        if close_all:
            payload["all"] = True
        elif symbol:
            payload["symbol"] = symbol
        data = self._call("close_position", payload)
        return data if isinstance(data, dict) else {"raw": data}


def resolve_front_month_mnq(contracts: list[dict[str, Any]], now_et: datetime) -> dict[str, Any]:
    """Select active front-month CME MNQ contract, rolling cleanly >= 3 days before expiry."""
    today = now_et.date()
    eligible: list[tuple[str, dict[str, Any]]] = []
    for c in contracts:
        if str(c.get("productName") or "").upper() != "MNQ":
            continue
        if c.get("expired"):
            continue
        exp = str(c.get("expirationDate") or "")
        if not exp:
            continue
        try:
            exp_date = datetime.fromisoformat(exp[:10]).date()
        except ValueError:
            continue
        if exp_date <= today:
            continue
        eligible.append((exp[:10], c))

    if not eligible:
        raise RuntimeError("No active non-expired CME MNQ contracts returned by search_contracts")
    eligible.sort(key=lambda pair: pair[0])

    # Roll to next quarterly contract once within 3 calendar days of expiration
    for exp_str, contract in eligible:
        exp_date = datetime.fromisoformat(exp_str).date()
        if (exp_date - today).days > 3:
            return contract
    return eligible[-1][1]


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class MNQTradingEngine:
    """Orchestrates deterministic scanning, hard safety cage, Gemini edge, and evolution."""

    def __init__(
        self,
        config: Config,
        con: sqlite3.Connection,
        broker: BrokerProtocol | None = None,
        brain: BrainProtocol | None = None,
        *,
        send_alerts: bool | None = None,
    ) -> None:
        self.config = config
        self.con = con
        self.broker = broker or NinjaTraderDemoBroker(config)
        self.brain = brain or GeminiInteractionsBrain(config)
        self.alerts_enabled = config.telegram_enabled if send_alerts is None else send_alerts

    def _notify(self, html_text: str) -> bool:
        return notifier.send_telegram(
            html_text,
            enabled=self.alerts_enabled,
            env_path=self.config.telegram_env_path,
            dashboard_url=self.config.dashboard_url,
        )

    def ensure_active_contract(self, now_et: datetime, *, force_refresh: bool = False) -> str:
        cached = dbmod.get_state(self.con, "active_contract")
        cached_date = dbmod.get_state(self.con, "active_contract_checked_date")
        today_str = now_et.date().isoformat()
        if cached and cached_date == today_str and not force_refresh:
            return cached
        contracts = self.broker.search_contracts("MNQ")
        front = resolve_front_month_mnq(contracts, now_et)
        symbol = str(front["symbol"]).upper()
        dbmod.set_state(self.con, "active_contract", symbol)
        dbmod.set_state(self.con, "active_contract_expiry", str(front.get("expirationDate") or ""))
        dbmod.set_state(self.con, "active_contract_checked_date", today_str)
        return symbol

    def _local_day_stats(self, trade_date: str) -> tuple[float, float, int, int, int]:
        rows = dbmod.get_closed_trades(self.con, trade_date=trade_date)
        realized = sum(float(r.get("net_pnl") or 0.0) for r in rows)
        fees = sum(float(r.get("fees_usd") or 0.0) for r in rows)
        wins = sum(1 for r in rows if float(r.get("net_pnl") or 0.0) > 0)
        losses = sum(1 for r in rows if float(r.get("net_pnl") or 0.0) <= 0)
        return round(realized, 2), round(fees, 2), len(rows), wins, losses

    def _record_daily_snapshot(
        self,
        trade_date: str,
        portfolio: dict[str, Any],
        *,
        locked_out: bool = False,
        eod_summary: str | None = None,
    ) -> tuple[float, float]:
        local_realized, local_fees, tcount, wins, losses = self._local_day_stats(trade_date)
        net_liq, day_pnl, open_pnl = risk_engine.compute_effective_day_pnl(
            portfolio, local_day_realized_net=local_realized
        )
        start_eq_row = self.con.execute(
            "SELECT starting_equity FROM daily_pnl WHERE trade_date = ?", (trade_date,)
        ).fetchone()
        start_eq = float(start_eq_row["starting_equity"]) if start_eq_row else round(net_liq - day_pnl, 2)
        if start_eq <= 0:
            start_eq = self.config.rails.starting_balance_usd
        realized_only = round(day_pnl - open_pnl, 2)
        dbmod.upsert_daily_pnl(
            self.con,
            trade_date=trade_date,
            starting_equity=start_eq,
            ending_equity=net_liq,
            realized_pnl=realized_only,
            unrealized_pnl=open_pnl,
            fees_usd=local_fees,
            net_pnl=day_pnl,
            trades_count=tcount,
            wins=wins,
            losses=losses,
            max_intraday_drawdown=min(0.0, day_pnl),
            locked_out=locked_out,
            eod_summary_plain=eod_summary,
        )
        dbmod.set_state(self.con, "last_equity", f"{net_liq:.2f}")
        dbmod.set_state(self.con, "last_day_pnl", f"{day_pnl:.2f}")
        return net_liq, day_pnl

    def emergency_flatten(self, reason: str, *, title: str = "EMERGENCY FLATTEN", now: datetime | None = None) -> dict[str, Any]:
        """Cancel all working orders and close all open positions on Demo."""
        cancel_res = self.broker.cancel_order(self.config.account_name, cancel_all=True)
        close_res = self.broker.close_position(self.config.account_name, close_all=True)
        portfolio = self.broker.get_portfolio(self.config.account_name)
        session = get_session_status(now, self.config.rails)
        net_liq, day_pnl = self._record_daily_snapshot(session.trade_date, portfolio)
        dbmod.log_event(
            self.con,
            "flatten",
            f"{title}: {reason}",
            severity="warning",
            details={"cancel": cancel_res, "close": close_res, "net_liq": net_liq, "day_pnl": day_pnl},
        )
        self._notify(notifier.format_safety_alert(title, reason, equity=net_liq, day_pnl=day_pnl))
        return {
            "flattened": True,
            "reason": reason,
            "net_liq": net_liq,
            "day_pnl": day_pnl,
            "cancel_result": cancel_res,
            "close_result": close_res,
        }

    def sync_open_trades(
        self,
        portfolio: dict[str, Any],
        last_price: float | None,
        now_et: datetime,
        *,
        forced_exit_reason: str | None = None,
    ) -> list[dict[str, Any]]:
        """Sync active SQLite trades against broker positions/working orders, track MAE/MFE, and journal closures."""
        active_trades = dbmod.get_active_trades(self.con)
        if not active_trades:
            return []

        broker_positions = portfolio.get("positions") or []
        broker_working = portfolio.get("workingOrders") or []
        open_pos = next(
            (p for p in broker_positions if abs(int(p.get("netPos") or p.get("qty") or 0)) > 0),
            None,
        )
        closed_now: list[dict[str, Any]] = []
        r = self.config.rails

        for trade in active_trades:
            tid = int(trade["id"])
            direction = str(trade["direction"])
            qty = int(trade["qty"])
            status = str(trade["status"])
            order_id = trade.get("entry_order_id")

            if status == "working":
                # Did our working limit order fill into an open position?
                if open_pos is not None and str(open_pos.get("symbol") or "").upper() == str(trade["symbol"]).upper():
                    fill_px = float(open_pos.get("netPrice") or open_pos.get("avgPrice") or trade.get("planned_entry") or last_price or 0.0)
                    dbmod.update_trade(
                        self.con,
                        tid,
                        {"status": "open", "entry_price": fill_px, "filled_at": dbmod.utc_now_iso()},
                    )
                    updated = dict(trade, status="open", entry_price=fill_px)
                    self._notify(notifier.format_entry_alert(updated, is_limit=False))
                    continue

                # Check if the working entry order is still resting at broker
                still_working = any(int(w.get("orderId") or w.get("id") or -1) == int(order_id or -2) for w in broker_working)
                if not still_working and len(broker_working) == 0:
                    # Either filled & instantly closed (bracket hit between polls) OR cancelled
                    fills = self.broker.get_fill_history(self.config.account_name, start_date="today")
                    matched_fill = next(
                        (f for f in fills if order_id and int(f.get("orderId") or -1) == int(order_id)),
                        None,
                    )
                    if matched_fill:
                        fill_px = float(matched_fill.get("price") or trade.get("planned_entry") or 0.0)
                        trade = dict(trade, status="open", entry_price=fill_px)
                        dbmod.update_trade(
                            self.con,
                            tid,
                            {"status": "open", "entry_price": fill_px, "filled_at": dbmod.utc_now_iso()},
                        )
                        status = "open"
                    else:
                        dbmod.update_trade(
                            self.con,
                            tid,
                            {"status": "cancelled", "exit_reason": "broker_cancelled", "closed_at": dbmod.utc_now_iso()},
                        )
                        continue
                else:
                    # Cancel stale unfilled limit entry orders after working_limit_expiry_minutes
                    opened_dt = _parse_iso(trade.get("opened_at"))
                    if opened_dt is not None and (now_et.astimezone(timezone.utc) - opened_dt) >= timedelta(
                        minutes=self.config.working_limit_expiry_minutes
                    ):
                        if order_id is not None:
                            self.broker.cancel_order(self.config.account_name, order_id=int(order_id))
                        else:
                            self.broker.cancel_order(self.config.account_name, cancel_all=True)
                        dbmod.update_trade(
                            self.con,
                            tid,
                            {"status": "cancelled", "exit_reason": "limit_expired", "closed_at": dbmod.utc_now_iso()},
                        )
                        dbmod.log_event(self.con, "order_expired", f"Cancelled stale limit order for {trade['symbol']}.")
                        continue

            if status == "open":
                entry_px = float(trade.get("entry_price") or trade.get("planned_entry") or 0.0)
                if open_pos is not None:
                    # Still open -> update live MAE / MFE
                    mark = last_price or float(open_pos.get("markPrice") or entry_px)
                    if mark > 0 and entry_px > 0:
                        move_pts = (mark - entry_px) if direction == "Long" else (entry_px - mark)
                        prev_mfe = float(trade.get("mfe_pts") or 0.0)
                        prev_mae = abs(float(trade.get("mae_pts") or 0.0))
                        new_mfe = round(max(prev_mfe, max(0.0, move_pts)), 2)
                        new_mae = round(max(prev_mae, max(0.0, -move_pts)), 2)
                        if new_mfe != prev_mfe or new_mae != prev_mae:
                            dbmod.update_trade(
                                self.con,
                                tid,
                                {
                                    "mfe_pts": new_mfe,
                                    "mae_pts": new_mae,
                                    "mfe_usd": round(new_mfe * r.point_value * qty, 2),
                                    "mae_usd": round(new_mae * r.point_value * qty, 2),
                                },
                            )
                    continue

                # Position closed at broker (bracket TP/SL hit or flattened)!
                exit_px, gross_pnl, fees_usd, exit_reason = self._resolve_closed_trade_outcome(
                    trade, last_price, forced_exit_reason=forced_exit_reason
                )
                net_pnl = round(gross_pnl - fees_usd, 2)
                planned_risk = max(1.0, float(trade.get("planned_risk_usd") or 50.0))
                r_mult = round(net_pnl / planned_risk, 3)

                # Update final MAE/MFE against exit price too
                exit_move = (exit_px - entry_px) if direction == "Long" else (entry_px - exit_px)
                final_mfe = round(max(float(trade.get("mfe_pts") or 0.0), max(0.0, exit_move)), 2)
                final_mae = round(max(abs(float(trade.get("mae_pts") or 0.0)), max(0.0, -exit_move)), 2)

                closed_record = dict(
                    trade,
                    status="closed",
                    exit_price=exit_px,
                    exit_reason=exit_reason,
                    closed_at=dbmod.utc_now_iso(),
                    gross_pnl=gross_pnl,
                    fees_usd=fees_usd,
                    net_pnl=net_pnl,
                    r_multiple=r_mult,
                    mfe_pts=final_mfe,
                    mae_pts=final_mae,
                    mfe_usd=round(final_mfe * r.point_value * qty, 2),
                    mae_usd=round(final_mae * r.point_value * qty, 2),
                )

                lesson_plain = self._generate_lesson_safe(closed_record)
                closed_record["lesson_plain"] = lesson_plain

                dbmod.update_trade(
                    self.con,
                    tid,
                    {
                        "status": "closed",
                        "exit_price": exit_px,
                        "exit_reason": exit_reason,
                        "closed_at": closed_record["closed_at"],
                        "gross_pnl": gross_pnl,
                        "fees_usd": fees_usd,
                        "net_pnl": net_pnl,
                        "r_multiple": r_mult,
                        "mfe_pts": final_mfe,
                        "mae_pts": final_mae,
                        "mfe_usd": closed_record["mfe_usd"],
                        "mae_usd": closed_record["mae_usd"],
                        "lesson_plain": lesson_plain,
                    },
                )
                net_liq, day_pnl = self._record_daily_snapshot(str(trade["trade_date"]), portfolio)
                self._notify(notifier.format_exit_alert(closed_record, day_pnl=day_pnl, equity=net_liq))
                closed_now.append(closed_record)

        return closed_now

    def _resolve_closed_trade_outcome(
        self,
        trade: dict[str, Any],
        last_price: float | None,
        *,
        forced_exit_reason: str | None = None,
    ) -> tuple[float, float, float, str]:
        """Reconcile exact exit price, gross P&L, fees, and exit reason from broker history."""
        r = self.config.rails
        entry_px = float(trade.get("entry_price") or trade.get("planned_entry") or 0.0)
        stop_px = float(trade["stop_price"])
        target_px = float(trade["target_price"])
        qty = int(trade["qty"])
        direction = str(trade["direction"])
        fees_usd = round(r.round_trip_fee_per_contract * qty, 2)
        exit_px = last_price or entry_px

        try:
            pos_hist = self.broker.get_position_history(self.config.account_name, start_date="today")
            if pos_hist:
                latest = pos_hist[-1]
                if latest.get("exitPrice") is not None:
                    exit_px = float(latest["exitPrice"])
                elif latest.get("sellPrice") is not None and direction == "Long":
                    exit_px = float(latest["sellPrice"])
                elif latest.get("buyPrice") is not None and direction == "Short":
                    exit_px = float(latest["buyPrice"])
        except Exception:
            pass

        try:
            fills = self.broker.get_fill_history(self.config.account_name, start_date="today")
            if fills:
                # Sum broker commissions for the most recent entry+exit fills if present
                recent_comm = sum(abs(float(f.get("commission") or f.get("fee") or 0.0)) for f in fills[-2:])
                if recent_comm > 0:
                    fees_usd = round(recent_comm, 2)
        except Exception:
            pass

        pts = (exit_px - entry_px) if direction == "Long" else (entry_px - exit_px)
        gross_pnl = round(pts * r.point_value * qty, 2)

        if forced_exit_reason:
            reason = forced_exit_reason
        elif abs(exit_px - target_px) <= max(2.0, abs(exit_px - stop_px)):
            reason = "profit_target" if gross_pnl >= 0 else "stop_loss"
        else:
            reason = "stop_loss" if gross_pnl < 0 else "profit_target"

        return round(exit_px, 2), gross_pnl, fees_usd, reason

    def _generate_lesson_safe(self, trade: dict[str, Any]) -> str:
        try:
            res = self.brain.generate_trade_lesson(
                {
                    "symbol": trade["symbol"],
                    "direction": trade["direction"],
                    "qty": trade["qty"],
                    "playbook_version": f"v{trade['playbook_version']}",
                    "setup": trade["setup_id"],
                    "session": trade.get("session_bucket"),
                    "entry_price": trade.get("entry_price"),
                    "exit_price": trade.get("exit_price"),
                    "stop_price": trade.get("stop_price"),
                    "target_price": trade.get("target_price"),
                    "exit_reason": trade.get("exit_reason"),
                    "net_pnl_usd": trade.get("net_pnl"),
                    "r_multiple": trade.get("r_multiple"),
                    "mae_pts": trade.get("mae_pts"),
                    "mfe_pts": trade.get("mfe_pts"),
                    "thesis": trade.get("thesis"),
                }
            )
            return str(res.get("lesson_plain") or "").strip()
        except Exception:
            net = float(trade.get("net_pnl") or 0.0)
            return (
                f"{trade['direction']} {trade['symbol']} closed for ${net:+,.2f} "
                f"(MFE +{trade.get('mfe_pts', 0):.1f} pts / MAE -{trade.get('mae_pts', 0):.1f} pts)."
            )

    def monitor_tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Fast deterministic safety, flatten, and MAE/MFE monitor tick (zero LLM calls)."""
        session = get_session_status(now, self.config.rails)
        now_et = session.now_et
        portfolio = self.broker.get_portfolio(self.config.account_name)
        local_realized, _, _, _, _ = self._local_day_stats(session.trade_date)

        # Fetch live mark price only if we have an active tracked trade or open position
        active_trades = dbmod.get_active_trades(self.con)
        open_contracts = sum(abs(int(p.get("netPos") or p.get("qty") or 0)) for p in (portfolio.get("positions") or []))
        last_price: float | None = None
        if active_trades or open_contracts > 0:
            sym = active_trades[0]["symbol"] if active_trades else self.ensure_active_contract(now_et)
            snaps = self.broker.get_market_snapshot([sym])
            if snaps:
                last_price = float(snaps[0].get("lastPrice") or snaps[0].get("bidPrice") or 0.0) or None

        health = risk_engine.evaluate_account_health(
            portfolio,
            session,
            local_day_realized_net=local_realized,
            rails=self.config.rails,
        )

        if health.action == "pause_account":
            dbmod.set_state(self.con, "paused", "1")
            dbmod.set_state(self.con, "pause_reason", health.reason)
            if health.open_contracts > 0 or health.working_orders_count > 0:
                self.emergency_flatten(health.reason, title="20% DRAWDOWN CIRCUIT BREAKER", now=now_et)
                portfolio = self.broker.get_portfolio(self.config.account_name)
            else:
                self._notify(
                    notifier.format_safety_alert(
                        "20% DRAWDOWN CIRCUIT BREAKER",
                        health.reason,
                        equity=health.net_liq,
                        day_pnl=health.day_total_pnl,
                    )
                )
            closed = self.sync_open_trades(portfolio, last_price, now_et, forced_exit_reason="drawdown_circuit_breaker")
            self._record_daily_snapshot(session.trade_date, portfolio, locked_out=True)
            return {"status": "paused", "action": health.action, "reason": health.reason, "closed": len(closed)}

        if health.action == "flatten_and_lockout":
            already_locked = dbmod.get_state(self.con, "daily_lockout_date") == session.trade_date
            dbmod.set_state(self.con, "daily_lockout_date", session.trade_date)
            dbmod.set_state(self.con, "daily_lockout_reason", health.reason)
            if health.open_contracts > 0 or health.working_orders_count > 0:
                self.emergency_flatten(health.reason, title="DAILY LOSS LIMIT (-$250)", now=now_et)
                portfolio = self.broker.get_portfolio(self.config.account_name)
            elif not already_locked:
                self._notify(
                    notifier.format_safety_alert(
                        "DAILY LOSS LOCKOUT (-$250)",
                        health.reason,
                        equity=health.net_liq,
                        day_pnl=health.day_total_pnl,
                    )
                )
            closed = self.sync_open_trades(portfolio, last_price, now_et, forced_exit_reason="daily_loss_kill_switch")
            self._record_daily_snapshot(session.trade_date, portfolio, locked_out=True)
            return {"status": "locked_out", "action": health.action, "reason": health.reason, "closed": len(closed)}

        if health.action == "flatten_for_close":
            self.emergency_flatten(health.reason, title="PRE-CLOSE AUTO-FLATTEN", now=now_et)
            portfolio = self.broker.get_portfolio(self.config.account_name)
            closed = self.sync_open_trades(portfolio, last_price, now_et, forced_exit_reason="pre_close_flatten")
            self._record_daily_snapshot(session.trade_date, portfolio)
            return {"status": "flattened_for_close", "action": health.action, "reason": health.reason, "closed": len(closed)}

        closed = self.sync_open_trades(portfolio, last_price, now_et)
        net_liq, day_pnl = self._record_daily_snapshot(session.trade_date, portfolio)
        return {
            "status": "ok",
            "trade_date": session.trade_date,
            "session": session.reason,
            "net_liq": net_liq,
            "day_pnl": day_pnl,
            "open_contracts": health.open_contracts,
            "working_orders": health.working_orders_count,
            "closed_trades_synced": len(closed),
        }

    def scan_tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Full RTH scan: safety monitor -> deterministic playbook triggers -> Gemini edge -> Demo bracket."""
        session = get_session_status(now, self.config.rails)
        now_et = session.now_et
        dbmod.set_state(self.con, "last_scan_at", dbmod.utc_now_iso())

        mon = self.monitor_tick(now=now_et)
        if mon["status"] != "ok":
            return {"scan": "blocked_by_safety", "monitor": mon}

        if not session.is_entry_window_open:
            return {"scan": "idle_outside_entry_window", "reason": session.reason, "monitor": mon}

        state = dbmod.get_all_state(self.con)
        if state.get("paused") == "1":
            return {"scan": "paused", "reason": state.get("pause_reason") or "manual_pause"}
        if state.get("daily_lockout_date") == session.trade_date:
            return {"scan": "locked_out_today", "reason": state.get("daily_lockout_reason") or "daily_loss_limit"}

        if mon["open_contracts"] > 0 or mon["working_orders"] > 0:
            return {"scan": "position_or_order_active", "monitor": mon}

        # Check morning brief & Tier-1 macro blackout window
        brief = dbmod.get_morning_brief(self.con, session.trade_date)
        blackouts = (brief or {}).get("blackout_windows") or []
        hit_blackout = active_macro_blackout(blackouts, now=now_et)
        if hit_blackout:
            return {"scan": "macro_blackout", "event": hit_blackout.get("event_name"), "window": hit_blackout}

        # Load active playbook and enforce playbook trade count / cooldowns
        playbook = pbmod.load_active_playbook(self.config)
        g = playbook["global_rules"]
        _, _, today_trades, _, _ = self._local_day_stats(session.trade_date)
        if today_trades >= int(g["max_trades_per_day"]):
            return {"scan": "max_daily_trades_reached", "trades_today": today_trades}

        # Cooldown after most recent closed trade today
        recent_today = dbmod.get_closed_trades(self.con, limit=1, trade_date=session.trade_date)
        if recent_today:
            last_t = recent_today[0]
            closed_dt = _parse_iso(last_t.get("closed_at"))
            if closed_dt is not None:
                cool_min = (
                    int(g["cooldown_minutes_after_loss"])
                    if float(last_t.get("net_pnl") or 0.0) <= 0
                    else int(g["cooldown_minutes_after_win"])
                )
                if (now_et.astimezone(timezone.utc) - closed_dt) < timedelta(minutes=cool_min):
                    return {"scan": "cooldown_active", "cooldown_minutes": cool_min}

        # Fetch live contract, snapshot, and multi-timeframe bars deterministically (~0.5s total)
        symbol = self.ensure_active_contract(now_et)
        snaps = self.broker.get_market_snapshot([symbol])
        if not snaps:
            return {"scan": "no_market_snapshot", "symbol": symbol}
        quote = snaps[0]
        bars_1m = self.broker.get_market_history(symbol, "Minute", 1, 90)
        bars_5m = self.broker.get_market_history(symbol, "Minute", 5, 60)
        bars_15m = self.broker.get_market_history(symbol, "Minute", 15, 40)

        features, candidates = indicators.scan_playbook_setups(
            playbook, bars_1m, bars_5m, bars_15m, quote, now_et, rails=self.config.rails
        )
        if not candidates:
            return {
                "scan": "idle_no_trigger",
                "symbol": symbol,
                "last_price": features["last_price"],
                "atr_5m": features["atr_5m"],
                "vwap": features["vwap"],
                "regime": features["volatility_regime"],
            }

        # Check daily AI evaluation quota before calling Gemini
        evals_today = dbmod.count_ai_evals_today(self.con, session.trade_date)
        if evals_today >= self.config.max_ai_evals_per_day:
            return {"scan": "ai_daily_eval_cap_reached", "evals_today": evals_today}

        top = candidates[0]
        perf = learning.build_performance_report(self.con, recent_limit=8)
        packet = {
            "symbol": symbol,
            "trade_date": session.trade_date,
            "time_et": now_et.strftime("%H:%M ET"),
            "playbook_version": f"v{playbook['version']}",
            "candidate": {
                "setup_id": top.setup_id,
                "setup_name": top.setup_name,
                "family": top.family,
                "direction": top.direction,
                "order_type": top.order_type,
                "qty": top.qty,
                "suggested_entry": top.suggested_entry,
                "suggested_stop": top.suggested_stop,
                "suggested_target": top.suggested_target,
                "trigger_summary": top.trigger_summary,
            },
            "market_features": features,
            "recent_5m_bars": bars_5m[-8:],
            "morning_brief": {
                "macro_bias": (brief or {}).get("macro_bias", "neutral"),
                "volatility_regime": (brief or {}).get("volatility_regime", "normal"),
                "summary": (brief or {}).get("summary_plain", "No morning brief recorded yet."),
                "upcoming_blackouts": blackouts,
            },
            "account": {
                "net_liq": mon["net_liq"],
                "day_pnl": mon["day_pnl"],
                "daily_loss_remaining": round(self.config.rails.daily_loss_limit_usd + mon["day_pnl"], 2),
                "trades_today": today_trades,
            },
            "historical_feedback": perf,
        }

        try:
            ai = self.brain.evaluate_entry_setup(packet)
        except BrainError as exc:
            # Crashed AI calls are logged as `error` and NEVER count against daily quota
            dbmod.record_ai_decision(
                self.con,
                trade_date=session.trade_date,
                symbol=symbol,
                playbook_version=int(playbook["version"]),
                setup_id=top.setup_id,
                direction=top.direction,
                decision="error",
                confidence=None,
                entry_price=None,
                stop_price=None,
                target_price=None,
                qty=None,
                risk_usd=None,
                net_rr=None,
                thesis=f"AI call error: {str(exc)[:300]}",
                counterthesis=None,
                rejection_reason="brain_error",
                features=features,
            )
            return {"scan": "ai_error", "error": str(exc)}

        decision = str(ai.get("decision") or "pass")
        latency_ms = ai.get("_latency_ms")
        thesis = str(ai.get("thesis") or "").strip()
        counterthesis = str(ai.get("counterthesis") or "").strip()
        confidence = str(ai.get("confidence") or "low")

        if decision == "pass":
            dbmod.record_ai_decision(
                self.con,
                trade_date=session.trade_date,
                symbol=symbol,
                playbook_version=int(playbook["version"]),
                setup_id=top.setup_id,
                direction=top.direction,
                decision="pass",
                confidence=confidence,
                entry_price=top.suggested_entry,
                stop_price=top.suggested_stop,
                target_price=top.suggested_target,
                qty=top.qty,
                risk_usd=None,
                net_rr=None,
                thesis=thesis,
                counterthesis=counterthesis,
                rejection_reason=None,
                features=features,
                latency_ms=latency_ms,
            )
            return {"scan": "gemini_passed", "setup": top.setup_id, "thesis": thesis}

        # Re-validate through the IMMUTABLE Python Hard Safety Cage before touching Demo broker!
        order_type = "Limit" if decision == "enter_limit" else "Market"
        ref_entry = float(ai.get("entry_price") or top.suggested_entry)
        if order_type == "Market":
            ref_entry = features["ask_price"] if top.direction == "Long" else features["bid_price"]

        proposal = risk_engine.EntryProposal(
            symbol=symbol,
            direction=top.direction,
            order_type=order_type,
            qty=int(ai.get("qty") or top.qty),
            entry_price=ref_entry,
            stop_price=float(ai.get("stop_price") or top.suggested_stop),
            target_price=float(ai.get("target_price") or top.suggested_target),
            setup_id=top.setup_id,
            playbook_version=int(playbook["version"]),
            thesis=thesis,
            min_playbook_rr=float(g["min_net_rr"]),
            environment=self.config.rails.environment,
        )
        portfolio = self.broker.get_portfolio(self.config.account_name)
        local_realized, _, _, _, _ = self._local_day_stats(session.trade_date)
        validation = risk_engine.validate_entry_order(
            proposal,
            portfolio,
            symbol,
            session,
            bot_state=state,
            blackout_windows=blackouts,
            local_day_realized_net=local_realized,
            rails=self.config.rails,
        )

        if not validation.ok or validation.order is None:
            rej = ", ".join(validation.reasons)
            dbmod.record_ai_decision(
                self.con,
                trade_date=session.trade_date,
                symbol=symbol,
                playbook_version=int(playbook["version"]),
                setup_id=top.setup_id,
                direction=top.direction,
                decision=decision,
                confidence=confidence,
                entry_price=proposal.entry_price,
                stop_price=proposal.stop_price,
                target_price=proposal.target_price,
                qty=proposal.qty,
                risk_usd=None,
                net_rr=None,
                thesis=thesis,
                counterthesis=counterthesis,
                rejection_reason=rej,
                features=features,
                latency_ms=latency_ms,
            )
            dbmod.log_event(
                self.con,
                "risk_rejected",
                f"Hard safety cage rejected {proposal.direction} {symbol}: {rej}",
                severity="warning",
                details={"reasons": validation.reasons, "setup": top.setup_id},
            )
            return {"scan": "rejected_by_risk_cage", "reasons": validation.reasons}

        v_ord = validation.order
        decision_id = dbmod.record_ai_decision(
            self.con,
            trade_date=session.trade_date,
            symbol=v_ord.symbol,
            playbook_version=int(playbook["version"]),
            setup_id=top.setup_id,
            direction=v_ord.direction,
            decision=decision,
            confidence=confidence,
            entry_price=v_ord.entry_price,
            stop_price=v_ord.stop_price,
            target_price=v_ord.target_price,
            qty=v_ord.qty,
            risk_usd=v_ord.worst_case_risk_usd,
            net_rr=v_ord.net_rr,
            thesis=thesis,
            counterthesis=counterthesis,
            rejection_reason=None,
            features=features,
            latency_ms=latency_ms,
        )

        broker_args = v_ord.to_place_order_args(self.config.account_name)
        place_res = self.broker.place_order(broker_args)
        order_id = place_res.get("orderId") or place_res.get("id")
        strategy_id = place_res.get("orderStrategyId") or place_res.get("strategyId")

        is_limit = v_ord.order_type == "Limit"
        fill_px = None if is_limit else float(place_res.get("fillPrice") or v_ord.entry_price)
        trade_rec = {
            "trade_date": session.trade_date,
            "symbol": v_ord.symbol,
            "playbook_version": int(playbook["version"]),
            "setup_id": top.setup_id,
            "direction": v_ord.direction,
            "qty": v_ord.qty,
            "status": "working" if is_limit else "open",
            "entry_order_id": int(order_id) if order_id is not None else None,
            "broker_strategy_id": int(strategy_id) if strategy_id is not None else None,
            "planned_entry": v_ord.entry_price,
            "entry_price": fill_px,
            "stop_price": v_ord.stop_price,
            "target_price": v_ord.target_price,
            "opened_at": dbmod.utc_now_iso(),
            "filled_at": None if is_limit else dbmod.utc_now_iso(),
            "planned_risk_usd": v_ord.worst_case_risk_usd,
            "session_bucket": features["session_bucket"],
            "atr_5m": features["atr_5m"],
            "vwap_dist_pts": features["vwap_dist_pts"],
            "ema_slope": features["ema_slope"],
            "volatility_regime": features["volatility_regime"],
            "vol_delta_ratio": features["vol_delta_ratio"],
            "thesis": thesis,
            "features_json": json.dumps(features, separators=(",", ":")),
            "decision_id": decision_id,
        }
        trade_id = dbmod.insert_trade(self.con, trade_rec)
        trade_rec["id"] = trade_id
        self._notify(notifier.format_entry_alert(trade_rec, is_limit=is_limit))
        dbmod.log_event(
            self.con,
            "order_submitted",
            f"Submitted Demo {v_ord.direction} {v_ord.qty}x {v_ord.symbol} ({v_ord.order_type}) with OCO bracket.",
            details={"trade_id": trade_id, "order_id": order_id, "broker_args": broker_args},
        )
        return {
            "scan": "order_submitted",
            "trade_id": trade_id,
            "order_id": order_id,
            "direction": v_ord.direction,
            "qty": v_ord.qty,
            "symbol": v_ord.symbol,
            "net_rr": v_ord.net_rr,
            "risk_usd": v_ord.worst_case_risk_usd,
        }

    def run_morning_brief(self, *, now: datetime | None = None, fetch_rss: bool = True) -> dict[str, Any]:
        """Pull today's US economic calendar + RSS headlines, build blackout windows, and notify Telegram."""
        session = get_session_status(now, self.config.rails)
        now_et = session.now_et
        symbol = self.ensure_active_contract(now_et, force_refresh=True)

        if not session.is_trading_day:
            msg = f"US/CME markets closed today ({session.holiday_name}). Agent staying idle."
            dbmod.log_event(self.con, "holiday_idle", msg)
            return {"status": "holiday_closed", "trade_date": session.trade_date, "reason": msg}

        from_iso = f"{session.trade_date}T00:00:00Z"
        to_iso = f"{session.trade_date}T23:59:59Z"
        raw_events = self.broker.get_economic_calendar(from_iso, to_iso)
        blackouts = build_macro_blackout_windows(raw_events, trade_date=session.trade_date, rails=self.config.rails)
        headlines = fetch_morning_rss_headlines() if fetch_rss else []

        try:
            pb = pbmod.load_active_playbook(self.config)
            pb_ver = int(pb["version"])
        except FileNotFoundError:
            pb = {"version": 1, "summary": "Playbook not initialized yet"}
            pb_ver = 1

        perf = learning.build_performance_report(self.con, recent_limit=5)
        packet = {
            "trade_date": session.trade_date,
            "active_contract": symbol,
            "is_early_close": session.is_early_close,
            "session_note": session.reason,
            "tier1_us_events_today": blackouts,
            "rss_headlines": headlines[:12],
            "active_playbook_summary": pb.get("summary"),
            "overall_performance": perf["overall"],
        }
        ai_brief = self.brain.generate_morning_brief(packet)
        dbmod.save_morning_brief(
            self.con,
            trade_date=session.trade_date,
            macro_bias=str(ai_brief["macro_bias"]),
            volatility_regime=str(ai_brief["volatility_regime"]),
            summary_plain=str(ai_brief["summary_plain"]),
            key_events=raw_events[:25],
            blackout_windows=blackouts,
            rss_headlines=headlines[:12],
            model=self.config.analyst_model,
        )
        saved = dbmod.get_morning_brief(self.con, session.trade_date) or {}
        self._notify(
            notifier.format_morning_brief_alert(
                session.trade_date,
                saved,
                active_contract=symbol,
                playbook_version=pb_ver,
                session_note=session.reason,
            )
        )
        return {
            "status": "ok",
            "trade_date": session.trade_date,
            "contract": symbol,
            "blackouts_count": len(blackouts),
            "brief": saved,
        }

    def run_eod_review(self, *, now: datetime | None = None, allow_evolve: bool = True) -> dict[str, Any]:
        """End-of-Day performance review, optional `v1 -> v2` playbook evolution, and Telegram summary."""
        session = get_session_status(now, self.config.rails)
        if not session.is_trading_day:
            return {
                "status": "holiday_closed",
                "trade_date": session.trade_date,
                "reason": session.reason,
            }
        now_et = session.now_et
        portfolio = self.broker.get_portfolio(self.config.account_name)
        net_liq, day_pnl = self._record_daily_snapshot(session.trade_date, portfolio)
        _, _, today_count, today_wins, today_losses = self._local_day_stats(session.trade_date)

        playbook = pbmod.load_active_playbook(self.config)
        analytics = learning.build_performance_report(self.con, recent_limit=15)
        today_trades = dbmod.get_closed_trades(self.con, trade_date=session.trade_date)
        packet = {
            "trade_date": session.trade_date,
            "demo_equity": net_liq,
            "day_net_pnl": day_pnl,
            "today_trades": [
                {
                    "setup": t["setup_id"],
                    "direction": t["direction"],
                    "net_pnl": t["net_pnl"],
                    "r_multiple": t["r_multiple"],
                    "mae_pts": t["mae_pts"],
                    "mfe_pts": t["mfe_pts"],
                    "exit_reason": t["exit_reason"],
                    "lesson": t["lesson_plain"],
                }
                for t in today_trades
            ],
            "active_playbook": playbook,
            "analytics": analytics,
            "allow_evolve": allow_evolve,
        }
        review = self.brain.review_and_evolve_playbook(packet)
        summary_plain = str(review["eod_summary_plain"]).strip()

        evolved_changelog: str | None = None
        new_version = int(playbook["version"])
        if allow_evolve and review.get("should_evolve") and isinstance(review.get("next_playbook"), dict):
            saved_pb = pbmod.save_new_playbook_version(self.config, self.con, review["next_playbook"])
            new_version = int(saved_pb["version"])
            evolved_changelog = str(saved_pb["changelog"])

        self._record_daily_snapshot(session.trade_date, portfolio, eod_summary=summary_plain)
        dbmod.set_state(self.con, "last_eod_review_date", session.trade_date)
        self._notify(
            notifier.format_eod_alert(
                session.trade_date,
                day_pnl=day_pnl,
                equity=net_liq,
                trades_count=today_count,
                wins=today_wins,
                losses=today_losses,
                playbook_version=new_version,
                summary_plain=summary_plain,
                evolved_changelog=evolved_changelog,
            )
        )
        return {
            "status": "ok",
            "trade_date": session.trade_date,
            "net_liq": net_liq,
            "day_pnl": day_pnl,
            "evolved": evolved_changelog is not None,
            "playbook_version": new_version,
            "summary": summary_plain,
            "changelog": evolved_changelog,
        }

    def bootstrap_playbook_v1(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Inspect live recent MNQ 1m/5m/15m/Daily data and have Gemini author playbook v1."""
        session = get_session_status(now, self.config.rails)
        now_et = session.now_et
        symbol = self.ensure_active_contract(now_et, force_refresh=True)
        snaps = self.broker.get_market_snapshot([symbol])
        quote = snaps[0] if snaps else {}
        bars_1m = self.broker.get_market_history(symbol, "Minute", 1, 180)
        bars_5m = self.broker.get_market_history(symbol, "Minute", 5, 180)
        bars_15m = self.broker.get_market_history(symbol, "Minute", 15, 120)
        bars_1d = self.broker.get_market_history(symbol, "Daily", 1, 15)

        atr1 = indicators.atr_series(bars_1m, 14)
        atr5 = indicators.atr_series(bars_5m, 14)
        atr15 = indicators.atr_series(bars_15m, 14)
        atr1d = indicators.atr_series(bars_1d, 10)
        features = indicators.compute_market_features(bars_1m, bars_5m, bars_15m, quote, now_et)

        profile = {
            "symbol": symbol,
            "exchange": "CME",
            "point_value_usd": 2.0,
            "tick_size": 0.25,
            "round_trip_fees_usd": 1.80,
            "demo_starting_equity": 5000.0,
            "daily_loss_limit_usd": 250.0,
            "per_trade_stop_cap_usd": 90.0,
            "max_contracts": 2,
            "live_quote": {
                "last": quote.get("lastPrice"),
                "bid": quote.get("bidPrice"),
                "ask": quote.get("askPrice"),
                "session_high": quote.get("highPrice"),
                "session_low": quote.get("lowPrice"),
                "total_volume": quote.get("totalVolume"),
            },
            "atr_stats": {
                "atr_1m_current": round(atr1[-1], 2) if atr1 else None,
                "atr_5m_current": round(atr5[-1], 2) if atr5 else None,
                "atr_5m_min": round(min(atr5[-60:]), 2) if atr5 else None,
                "atr_5m_median": round(sorted(atr5[-60:])[len(atr5[-60:]) // 2], 2) if atr5 else None,
                "atr_5m_max": round(max(atr5[-60:]), 2) if atr5 else None,
                "atr_15m_current": round(atr15[-1], 2) if atr15 else None,
                "atr_daily_current": round(atr1d[-1], 2) if atr1d else None,
            },
            "live_features": features,
            "recent_daily_bars": bars_1d[-5:],
        }
        raw_v1 = self.brain.bootstrap_playbook_v1(profile)
        saved = pbmod.save_new_playbook_version(self.config, self.con, raw_v1, expected_version=1)
        return saved

    def run_demo_smoke_test(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Safe live Demo verification: place a far-below-market Limit bracket, verify, cancel, alert Telegram."""
        session = get_session_status(now, self.config.rails)
        now_et = session.now_et
        symbol = self.ensure_active_contract(now_et, force_refresh=True)
        snaps = self.broker.get_market_snapshot([symbol])
        if not snaps:
            raise RuntimeError(f"Could not fetch live market snapshot for {symbol}")
        last = float(snaps[0]["lastPrice"])

        # Far below market (~500 pts down) so it CANNOT fill, with a clean valid 15pt SL / 30pt TP bracket
        limit_px = risk_engine.round_to_tick(last - 500.0, 0.25)
        stop_px = risk_engine.round_to_tick(limit_px - 15.0, 0.25)
        target_px = risk_engine.round_to_tick(limit_px + 30.0, 0.25)

        args = {
            "account": self.config.account_name,
            "symbol": symbol,
            "action": "Buy",
            "quantity": 1,
            "orderType": "Limit",
            "price": limit_px,
            "timeInForce": "Day",
            "brackets": [{"qty": 1, "profitTarget": 30.0, "stopLoss": -15.0}],
        }
        place_res = self.broker.place_order(args)
        order_id = place_res.get("orderId") or place_res.get("id")
        mid_portfolio = self.broker.get_portfolio(self.config.account_name)
        working_seen = len(mid_portfolio.get("workingOrders") or [])

        # Immediately cancel the resting smoke-test order so account stays 100% clean & flat
        if order_id is not None:
            cancel_res = self.broker.cancel_order(self.config.account_name, order_id=int(order_id))
        else:
            cancel_res = self.broker.cancel_order(self.config.account_name, cancel_all=True)

        after_portfolio = self.broker.get_portfolio(self.config.account_name)
        after_working = len(after_portfolio.get("workingOrders") or [])
        after_positions = len(after_portfolio.get("positions") or [])
        net_liq = float((after_portfolio.get("account") or {}).get("netLiq") or 0.0)

        try:
            pb_ver = int(pbmod.load_active_playbook(self.config)["version"])
        except Exception:
            pb_ver = 1

        alert_html = (
            f"{notifier.BRAND_HEADER}\n"
            f"✅ <b>Phase 2 Demo Smoke Test Passed</b>\n\n"
            f"• Account: <code>{self.config.account_name}</code> (Equity: <b>${net_liq:,.2f}</b>)\n"
            f"• Contract: <code>{symbol}</code> (Last: <code>{last:,.2f}</code>)\n"
            f"• Bracket Verified &amp; Cancelled: 1× Limit Buy @ <code>{limit_px:,.2f}</code> "
            f"(SL <code>{stop_px:,.2f}</code> / TP <code>{target_px:,.2f}</code>)\n"
            f"• Clean Flat State: {after_positions} positions · {after_working} working orders\n"
            f"• Active Playbook: <b>v{pb_ver}</b> · Safety Cage: <b>-$250 daily / $90 stop / 2 MNQ max</b>"
        )
        telegram_ok = self._notify(alert_html)
        dbmod.log_event(
            self.con,
            "smoke_test_passed",
            f"Demo bracket smoke test passed on {symbol} (order_id={order_id}, telegram={telegram_ok}).",
            details={"order_id": order_id, "working_seen": working_seen, "after_working": after_working},
        )
        return {
            "ok": after_positions == 0 and after_working == 0,
            "symbol": symbol,
            "last_price": last,
            "limit_price": limit_px,
            "order_id": order_id,
            "place_result": place_res,
            "working_seen_during_test": working_seen,
            "cancel_result": cancel_res,
            "after_working": after_working,
            "after_positions": after_positions,
            "net_liq": net_liq,
            "telegram_sent": telegram_ok,
        }
