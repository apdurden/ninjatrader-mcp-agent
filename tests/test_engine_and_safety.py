"""Comprehensive safety-cage, calendar, playbook evolution, and simulated lifecycle tests."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from mnq_agent import db as dbmod
from mnq_agent import learning
from mnq_agent import notifier
from mnq_agent import playbook as pbmod
from mnq_agent import risk_engine
from mnq_agent.brain import (
    ENTRY_GATE_SCHEMA,
    BrainError,
    GeminiInteractionsBrain,
    MockBrain,
    parse_structured_json,
)
from mnq_agent.calendar_guard import (
    ET_TZ,
    active_macro_blackout,
    build_macro_blackout_windows,
    get_session_status,
)
from mnq_agent.config import Config, HardSafetyRails
from mnq_agent.engine import MNQTradingEngine, resolve_front_month_mnq
from mnq_agent.file_lock import FileLockTimeoutError, exclusive_file_lock


def _sample_playbook(version: int = 1) -> dict[str, Any]:
    return {
        "version": version,
        "summary": "Intraday MNQ VWAP pullback and sweep reversal playbook.",
        "changelog": "Initial test playbook v1",
        "global_rules": {
            "opening_range_wait_minutes": 5,
            "avoid_session_buckets": [],
            "max_trades_per_day": 5,
            "cooldown_minutes_after_loss": 15,
            "cooldown_minutes_after_win": 5,
            "min_net_rr": 1.8,
            "default_qty": 1,
            "max_spread_ticks": 4,
        },
        "setups": [
            {
                "id": "vwap_pullback_trend",
                "name": "VWAP Trend Pullback",
                "family": "vwap_pullback",
                "enabled": True,
                "direction": "both",
                "order_type": "Market",
                "qty": 1,
                "atr_stop_mult": 1.0,
                "atr_target_mult": 2.2,
                "min_atr_5m": 4.0,
                "max_atr_5m": 60.0,
                "min_vol_ratio": 0.5,
                "allowed_sessions": ["open_drive", "mid_morning", "lunch_chop", "afternoon", "power_hour"],
                "hypothesis": "Pullbacks to session VWAP in a clean intraday trend offer favorable asymmetric risk.",
                "params": {
                    "ema_fast": 9,
                    "ema_slow": 21,
                    "pullback_atr_mult": 0.75,
                    "orb_minutes": 15,
                    "lookback_bars": 14,
                    "vwap_ext_atr": 1.8,
                    "min_delta_ratio": 0.05,
                },
            }
        ],
    }


def _make_bullish_vwap_pullback_bars(now_et: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Construct synthetic 1m/5m/15m bars producing a crisp Long vwap_pullback trigger."""
    rth_open = datetime(now_et.year, now_et.month, now_et.day, 9, 30, tzinfo=ET_TZ)
    bars_5m: list[dict[str, Any]] = []
    px = 26700.0
    # 30 bars trending up smoothly, then last bar pulls back to VWAP and closes bullish
    for i in range(29):
        ts = (rth_open + timedelta(minutes=(i - 20) * 5)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        o = px
        c = px + 3.5
        bars_5m.append({
            "timestamp": ts,
            "open": o,
            "high": c + 6.0,
            "low": o - 4.0,
            "close": c,
            "upVolume": 1400,
            "downVolume": 900,
        })
        px = c

    # Approximate RTH VWAP (~26780); make final COMPLETED 5m bar (5m before now_et) dip near VWAP and bounce strongly
    last_ts = (now_et - timedelta(minutes=5)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    bars_5m.append({
        "timestamp": last_ts,
        "open": 26778.0,
        "high": 26798.0,
        "low": 26770.0,
        "close": 26795.0,
        "upVolume": 2200,
        "downVolume": 900,
    })
    # Append an IN-PROGRESS 35-second-old forming 5m bar with tiny partial volume (must be ignored by scanner!)
    forming_ts = (now_et - timedelta(seconds=35)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    bars_5m.append({
        "timestamp": forming_ts,
        "open": 26795.0,
        "high": 26796.0,
        "low": 26794.0,
        "close": 26795.25,
        "upVolume": 95,
        "downVolume": 110,
    })

    # Build 1m bars matching RTH so VWAP lands around 26787-26789 (making 26795 a clean ~7pt pullback bounce)
    bars_1m: list[dict[str, Any]] = []
    for i in range(45):
        ts = (rth_open + timedelta(minutes=i)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        base = 26770.0 + i * 0.8
        bars_1m.append({
            "timestamp": ts,
            "open": base,
            "high": base + 3.0,
            "low": base - 2.0,
            "close": base + 1.0,
            "upVolume": 450,
            "downVolume": 300,
        })

    bars_15m: list[dict[str, Any]] = []
    for i in range(25):
        ts = (rth_open + timedelta(minutes=(i - 20) * 15)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        base = 26620.0 + i * 7.5
        bars_15m.append({
            "timestamp": ts,
            "open": base,
            "high": base + 12.0,
            "low": base - 5.0,
            "close": base + 7.5,
            "upVolume": 3500,
            "downVolume": 2200,
        })

    quote = {
        "symbol": "MNQZ6",
        "lastPrice": 26795.0,
        "bidPrice": 26794.75,
        "askPrice": 26795.25,
    }
    return bars_1m, bars_5m, bars_15m, quote


class _FakeDemoBroker:
    def __init__(self, equity: float = 5000.0) -> None:
        self.net_liq = equity
        self.day_pnl = 0.0
        self.open_pnl = 0.0
        self.realized_pnl = 0.0
        self.positions: list[dict[str, Any]] = []
        self.working_orders: list[dict[str, Any]] = []
        self.placed_orders: list[dict[str, Any]] = []
        self.cancelled_all_calls = 0
        self.closed_all_calls = 0
        self.bars_1m: list[dict[str, Any]] = []
        self.bars_5m: list[dict[str, Any]] = []
        self.bars_15m: list[dict[str, Any]] = []
        self.quote: dict[str, Any] = {"symbol": "MNQZ6", "lastPrice": 26795.0, "bidPrice": 26794.75, "askPrice": 26795.25}
        self.position_history: list[dict[str, Any]] = []
        self.fill_history: list[dict[str, Any]] = []
        self.econ_events: list[dict[str, Any]] = []

    def get_user_profile(self) -> dict[str, Any]:
        return {"accounts": [{"name": "DEMO_TEST_001", "active": True}]}

    def get_portfolio(self, account: str) -> dict[str, Any]:
        return {
            "account": {
                "name": account,
                "netLiq": self.net_liq,
                "cashBalance": self.net_liq,
                "openPnL": self.open_pnl,
                "realizedPnL": self.realized_pnl,
                "dayPnL": self.day_pnl,
            },
            "positions": list(self.positions),
            "workingOrders": list(self.working_orders),
        }

    def search_contracts(self, text: str) -> list[dict[str, Any]]:
        # Intentionally unsorted, matching real NinjaTrader MCP behavior!
        return [
            {"symbol": "MNQM7", "productName": "MNQ", "expirationDate": "2027-06-17", "expired": False},
            {"symbol": "MNQZ6", "productName": "MNQ", "expirationDate": "2026-12-18", "expired": False},
            {"symbol": "MNQH7", "productName": "MNQ", "expirationDate": "2027-03-19", "expired": False},
        ]

    def get_market_snapshot(self, symbols: list[str]) -> list[dict[str, Any]]:
        return [self.quote]

    def get_market_history(self, symbol: str, bar_type: str, bar_size: int, count: int) -> list[dict[str, Any]]:
        if bar_size == 1:
            return self.bars_1m
        if bar_size == 5:
            return self.bars_5m
        return self.bars_15m

    def get_economic_calendar(self, from_iso: str, to_iso: str) -> list[dict[str, Any]]:
        return self.econ_events

    def get_fill_history(self, account: str, start_date: str = "today") -> list[dict[str, Any]]:
        return self.fill_history

    def get_position_history(self, account: str, start_date: str = "today") -> list[dict[str, Any]]:
        return self.position_history

    def place_order(self, args: dict[str, Any]) -> dict[str, Any]:
        self.placed_orders.append(args)
        oid = 1000 + len(self.placed_orders)
        fill_px = float(args.get("price") or self.quote["askPrice"])
        if args["orderType"] == "Market":
            qty = int(args["quantity"])
            signed = qty if args["action"] == "Buy" else -qty
            self.positions = [{"symbol": args["symbol"], "netPos": signed, "netPrice": fill_px}]
        else:
            self.working_orders = [{"orderId": oid, "symbol": args["symbol"], "orderQty": args["quantity"]}]
        return {"orderId": oid, "orderStrategyId": oid + 500, "fillPrice": fill_px}

    def cancel_order(self, account: str, *, order_id: int | None = None, cancel_all: bool = False) -> dict[str, Any]:
        if cancel_all:
            self.cancelled_all_calls += 1
        self.working_orders = []
        return {"cancelled": True}

    def close_position(self, account: str, *, symbol: str | None = None, close_all: bool = False) -> dict[str, Any]:
        if close_all:
            self.closed_all_calls += 1
        self.positions = []
        self.open_pnl = 0.0
        return {"closed": True}


class _FakeBrain:
    def __init__(self, entry_response: dict[str, Any] | Exception | None = None) -> None:
        self.entry_response = entry_response
        self.entry_calls = 0

    def generate_morning_brief(self, packet: dict[str, Any]) -> dict[str, Any]:
        return {
            "macro_bias": "bullish",
            "volatility_regime": "normal",
            "summary_plain": "Constructive tech bid heading into the US open with one scheduled morning release.",
            "key_risks": ["Morning economic release volatility"],
        }

    def evaluate_entry_setup(self, packet: dict[str, Any]) -> dict[str, Any]:
        self.entry_calls += 1
        if isinstance(self.entry_response, Exception):
            raise self.entry_response
        if self.entry_response is not None:
            return self.entry_response
        cand = packet["candidate"]
        return {
            "decision": "enter_market",
            "qty": 1,
            "entry_price": cand["suggested_entry"],
            "stop_price": cand["suggested_stop"],
            "target_price": cand["suggested_target"],
            "confidence": "high",
            "thesis": "Strong morning uptrend bounced cleanly off session VWAP with heavy buying volume.",
            "counterthesis": "A sharp loss of VWAP would invalidate momentum.",
            "_latency_ms": 1200,
        }

    def generate_trade_lesson(self, packet: dict[str, Any]) -> dict[str, Any]:
        return {
            "lesson_plain": "Holding above VWAP gave a clean push to the profit target with minimal drawdown.",
            "execution_grade": "A",
        }

    def bootstrap_playbook_v1(self, packet: dict[str, Any]) -> dict[str, Any]:
        return _sample_playbook(1)

    def review_and_evolve_playbook(self, packet: dict[str, Any]) -> dict[str, Any]:
        nxt = _sample_playbook(2)
        nxt["changelog"] = "Tightened stop multiplier slightly based on low MAE across winning trades."
        nxt["global_rules"]["avoid_session_buckets"] = ["lunch_chop"]
        return {
            "eod_summary_plain": "Solid Demo session respecting all risk limits.",
            "should_evolve": True,
            "evolution_reason": "Avoiding midday chop improves expectancy.",
            "next_playbook": nxt,
        }


class TestCalendarAndMacroGuards(unittest.TestCase):
    def test_us_holidays_early_closes_and_rth_flatten_windows(self) -> None:
        # Thanksgiving 2026-11-26 -> full holiday closure
        thx = get_session_status(datetime(2026, 11, 26, 11, 0, tzinfo=ET_TZ))
        self.assertFalse(thx.is_trading_day)
        self.assertFalse(thx.is_rth_open)
        self.assertTrue(thx.should_hard_flatten)
        self.assertIn("Thanksgiving", thx.holiday_name or "")

        # Good Friday 2026-04-03 -> full holiday closure
        gf = get_session_status(datetime(2026, 4, 3, 10, 30, tzinfo=ET_TZ))
        self.assertFalse(gf.is_trading_day)
        self.assertIn("Good Friday", gf.holiday_name or "")

        # Black Friday 2026-11-27 -> 1:00 PM ET early close!
        bf_open = get_session_status(datetime(2026, 11, 27, 10, 30, tzinfo=ET_TZ))
        self.assertTrue(bf_open.is_early_close)
        self.assertTrue(bf_open.is_entry_window_open)
        self.assertFalse(bf_open.should_hard_flatten)

        bf_no_new = get_session_status(datetime(2026, 11, 27, 12, 46, tzinfo=ET_TZ))
        self.assertFalse(bf_no_new.is_entry_window_open)
        self.assertFalse(bf_no_new.should_hard_flatten)

        bf_flatten = get_session_status(datetime(2026, 11, 27, 12, 55, tzinfo=ET_TZ))
        self.assertTrue(bf_flatten.should_hard_flatten)

        # Normal Tuesday 2026-11-24
        tue_pre = get_session_status(datetime(2026, 11, 24, 9, 15, tzinfo=ET_TZ))
        self.assertFalse(tue_pre.is_rth_open)
        self.assertTrue(tue_pre.should_hard_flatten)

        tue_ok = get_session_status(datetime(2026, 11, 24, 10, 30, tzinfo=ET_TZ))
        self.assertTrue(tue_ok.is_rth_open)
        self.assertTrue(tue_ok.is_entry_window_open)
        self.assertFalse(tue_ok.should_hard_flatten)

        tue_no_new = get_session_status(datetime(2026, 11, 24, 15, 46, tzinfo=ET_TZ))
        self.assertFalse(tue_no_new.is_entry_window_open)

        tue_flat = get_session_status(datetime(2026, 11, 24, 15, 55, tzinfo=ET_TZ))
        self.assertTrue(tue_flat.should_hard_flatten)

    def test_macro_blackout_windows(self) -> None:
        events = [
            {"country": "SGP", "eventName": "GDP (YoY)", "date": "2026-11-24T15:00:00Z", "importance": 3},
            {"country": "USA", "eventName": "FOMC Rate Decision", "date": "2026-11-24T19:00:00Z", "importance": 3},  # 14:00 ET
            {"country": "USA", "eventName": "Retail Sales (MoM)", "date": "2026-11-24T13:30:00Z", "importance": 2},  # 08:30 ET
        ]
        windows = build_macro_blackout_windows(events, trade_date="2026-11-24")
        self.assertEqual(len(windows), 2)
        # FOMC gets +-10m blackout (13:50-14:10 ET)
        hit = active_macro_blackout(windows, now=datetime(2026, 11, 24, 13, 55, tzinfo=ET_TZ))
        self.assertIsNotNone(hit)
        self.assertIn("FOMC", hit["event_name"])
        miss = active_macro_blackout(windows, now=datetime(2026, 11, 24, 14, 15, tzinfo=ET_TZ))
        self.assertIsNone(miss)


class TestHardSafetyCage(unittest.TestCase):
    def setUp(self) -> None:
        self.rth_now = datetime(2026, 11, 24, 10, 30, tzinfo=ET_TZ)
        self.session = get_session_status(self.rth_now)
        self.portfolio = {
            "account": {"name": "DEMO_TEST_001", "netLiq": 5000.0, "dayPnL": 0.0, "openPnL": 0.0, "realizedPnL": 0.0},
            "positions": [],
            "workingOrders": [],
        }

    def test_long_and_short_bracket_signed_offsets_and_caps(self) -> None:
        # Valid Long: 1 MNQ, 20pt stop ($40 + $2.80 = $42.80 risk), 45pt target ($90 - $2.80 = $87.20 -> 2.04R)
        long_prop = risk_engine.EntryProposal(
            symbol="MNQZ6", direction="Long", order_type="Market", qty=1,
            entry_price=26800.0, stop_price=26780.0, target_price=26845.0,
            setup_id="vwap_pullback", playbook_version=1, thesis="Clean long",
        )
        res = risk_engine.validate_entry_order(long_prop, self.portfolio, "MNQZ6", self.session)
        self.assertTrue(res.ok, msg=res.reasons)
        assert res.order is not None
        self.assertEqual(res.order.action, "Buy")
        self.assertEqual(res.order.stop_offset_pts, -20.0)
        self.assertEqual(res.order.target_offset_pts, 45.0)
        self.assertEqual(res.order.fees_usd, 1.80)
        self.assertGreater(res.order.net_rr, 2.0)

        # Valid Short: 1 MNQ, stop ABOVE entry (+20), target BELOW entry (-45)
        short_prop = risk_engine.EntryProposal(
            symbol="MNQZ6", direction="Short", order_type="Limit", qty=1,
            entry_price=26800.0, stop_price=26820.0, target_price=26755.0,
            setup_id="vwap_pullback", playbook_version=1, thesis="Clean short",
        )
        sres = risk_engine.validate_entry_order(short_prop, self.portfolio, "MNQZ6", self.session)
        self.assertTrue(sres.ok, msg=sres.reasons)
        assert sres.order is not None
        self.assertEqual(sres.order.action, "Sell")
        self.assertEqual(sres.order.stop_offset_pts, 20.0)
        self.assertEqual(sres.order.target_offset_pts, -45.0)
        args = sres.order.to_place_order_args("DEMO_TEST_001")
        self.assertEqual(args["brackets"][0]["stopLoss"], 20.0)
        self.assertEqual(args["brackets"][0]["profitTarget"], -45.0)

    def test_rejects_max_contracts_per_trade_risk_live_env_and_non_mnq(self) -> None:
        # 3 contracts -> rejected
        p_qty = risk_engine.EntryProposal(
            symbol="MNQZ6", direction="Long", order_type="Market", qty=3,
            entry_price=26800.0, stop_price=26790.0, target_price=26825.0,
            setup_id="s", playbook_version=1, thesis="t",
        )
        r1 = risk_engine.validate_entry_order(p_qty, self.portfolio, "MNQZ6", self.session)
        self.assertFalse(r1.ok)
        self.assertTrue(any("qty_out_of_bounds" in x for x in r1.reasons))

        # Per-trade risk > $90 stop cap (50pt * $2 * 1 = $100) -> rejected
        p_risk = risk_engine.EntryProposal(
            symbol="MNQZ6", direction="Long", order_type="Market", qty=1,
            entry_price=26800.0, stop_price=26750.0, target_price=26920.0,
            setup_id="s", playbook_version=1, thesis="t",
        )
        r2 = risk_engine.validate_entry_order(p_risk, self.portfolio, "MNQZ6", self.session)
        self.assertFalse(r2.ok)
        self.assertTrue(any("exceeds_cap" in x for x in r2.reasons))

        # Live environment & non-MNQ instrument -> rejected
        p_live = risk_engine.EntryProposal(
            symbol="ESZ6", direction="Long", order_type="Market", qty=1,
            entry_price=6000.0, stop_price=5990.0, target_price=6025.0,
            setup_id="s", playbook_version=1, thesis="t", environment="live",
        )
        r3 = risk_engine.validate_entry_order(p_live, self.portfolio, "MNQZ6", self.session)
        self.assertFalse(r3.ok)
        self.assertIn("non_demo_environment_blocked", r3.reasons)
        self.assertTrue(any("instrument_must_be_active_front_month" in x for x in r3.reasons))

        # Remaining daily loss budget check: already -$220 today -> $42.80 trade rejected!
        tight_port = {
            "account": {"name": "DEMO_TEST_001", "netLiq": 4780.0, "dayPnL": -220.0, "openPnL": 0.0, "realizedPnL": -220.0},
            "positions": [],
            "workingOrders": [],
        }
        p_ok_normally = risk_engine.EntryProposal(
            symbol="MNQZ6", direction="Long", order_type="Market", qty=1,
            entry_price=26800.0, stop_price=26780.0, target_price=26845.0,
            setup_id="s", playbook_version=1, thesis="t",
        )
        r4 = risk_engine.validate_entry_order(p_ok_normally, tight_port, "MNQZ6", self.session)
        self.assertFalse(r4.ok)
        self.assertTrue(any("exceeds_daily_remaining" in x for x in r4.reasons))

    def test_front_month_resolver_sorts_and_rolls_near_expiry(self) -> None:
        contracts = [
            {"symbol": "MNQM7", "productName": "MNQ", "expirationDate": "2027-06-17", "expired": False},
            {"symbol": "MNQZ6", "productName": "MNQ", "expirationDate": "2026-12-18", "expired": False},
            {"symbol": "MNQH7", "productName": "MNQ", "expirationDate": "2027-03-19", "expired": False},
        ]
        # Nov 24 -> MNQZ6
        c1 = resolve_front_month_mnq(contracts, datetime(2026, 11, 24, 10, 0, tzinfo=ET_TZ))
        self.assertEqual(c1["symbol"], "MNQZ6")
        # Dec 16 (2 days before Dec 18 expiry) -> rolls forward to MNQH7!
        c2 = resolve_front_month_mnq(contracts, datetime(2026, 12, 16, 10, 0, tzinfo=ET_TZ))
        self.assertEqual(c2["symbol"], "MNQH7")


class TestLifecycleKillSwitchAndEvolution(unittest.TestCase):
    def _make_env(self, tmp: str) -> tuple[Config, Any, _FakeDemoBroker, _FakeBrain, MNQTradingEngine]:
        root = Path(tmp)
        cfg = Config(
            project_root=root,
            db_path=root / "data" / "mnq.db",
            lock_path=root / "data" / ".lock",
            token_path=root / "data" / "tok.json",
            playbook_path=root / "strategy_playbook.json",
            playbook_history_dir=root / "playbook_history",
            telegram_enabled=False,
        )
        cfg.ensure_dirs()
        con = dbmod.init_db(cfg.db_path)
        pbmod.save_new_playbook_version(cfg, con, _sample_playbook(1), expected_version=1)
        broker = _FakeDemoBroker(equity=5000.0)
        brain = _FakeBrain()
        engine = MNQTradingEngine(cfg, con, broker=broker, brain=brain, send_alerts=False)
        return cfg, con, broker, brain, engine

    def test_daily_loss_kill_switch_flattens_and_locks_out_rest_of_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, con, broker, _, engine = self._make_env(tmp)
            with contextlib.closing(con):
                now_et = datetime(2026, 11, 24, 11, 0, tzinfo=ET_TZ)
                broker.positions = [{"symbol": "MNQZ6", "netPos": 2, "netPrice": 26800.0}]
                broker.open_pnl = -255.0
                broker.day_pnl = -255.0
                broker.net_liq = 4745.0

                res = engine.monitor_tick(now=now_et)
                self.assertEqual(res["status"], "locked_out")
                self.assertEqual(broker.closed_all_calls, 1)
                self.assertEqual(broker.cancelled_all_calls, 1)
                self.assertEqual(dbmod.get_state(con, "daily_lockout_date"), "2026-11-24")

                # Next scan tick on same day stays locked out even if balance is flat now
                broker.day_pnl = -240.0  # Even if slightly better, lockout persists until next trading day!
                scan_res = engine.scan_tick(now=now_et + timedelta(minutes=10))
                self.assertEqual(scan_res["scan"], "locked_out_today")

    def test_20pct_drawdown_pauses_account_and_preclose_flattens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, con, broker, _, engine = self._make_env(tmp)
            with contextlib.closing(con):
                # 1. Pre-close flatten at 3:55 PM ET
                broker.positions = [{"symbol": "MNQZ6", "netPos": 1, "netPrice": 26800.0}]
                res_close = engine.monitor_tick(now=datetime(2026, 11, 24, 15, 55, tzinfo=ET_TZ))
                self.assertEqual(res_close["status"], "flattened_for_close")
                self.assertEqual(broker.closed_all_calls, 1)

                # 2. 20% total drawdown circuit breaker ($3,995 <= $4,000 floor)
                broker.net_liq = 3995.0
                broker.day_pnl = -50.0
                res_dd = engine.monitor_tick(now=datetime(2026, 11, 25, 10, 30, tzinfo=ET_TZ))
                self.assertEqual(res_dd["status"], "paused")
                self.assertEqual(dbmod.get_state(con, "paused"), "1")

    def test_full_trade_lifecycle_mae_mfe_fees_and_playbook_evolution_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, con, broker, brain, engine = self._make_env(tmp)
            with contextlib.closing(con):
                now_et = datetime(2026, 11, 24, 10, 15, tzinfo=ET_TZ)
                b1, b5, b15, q = _make_bullish_vwap_pullback_bars(now_et)
                broker.bars_1m, broker.bars_5m, broker.bars_15m, broker.quote = b1, b5, b15, q

                # 1. Trigger fires -> Gemini approves -> Bracket order submitted!
                scan_res = engine.scan_tick(now=now_et)
                self.assertEqual(scan_res["scan"], "order_submitted", msg=scan_res)
                self.assertEqual(len(broker.placed_orders), 1)
                self.assertEqual(broker.placed_orders[0]["action"], "Buy")
                self.assertIn("brackets", broker.placed_orders[0])

                # 2. Price dips 5 pts (MAE), then rallies 25 pts (MFE)
                broker.quote = {"symbol": "MNQZ6", "lastPrice": 26790.25, "bidPrice": 26790.0, "askPrice": 26790.5}
                engine.monitor_tick(now=now_et + timedelta(minutes=2))
                broker.quote = {"symbol": "MNQZ6", "lastPrice": 26820.25, "bidPrice": 26820.0, "askPrice": 26820.5}
                engine.monitor_tick(now=now_et + timedelta(minutes=4))

                active = dbmod.get_active_trades(con)
                self.assertEqual(len(active), 1)
                self.assertAlmostEqual(active[0]["mae_pts"], 5.0, places=1)
                self.assertAlmostEqual(active[0]["mfe_pts"], 25.0, places=1)

                # 3. Broker bracket target fills -> position disappears -> trade closed & journaled!
                exit_px = active[0]["target_price"]
                broker.positions = []
                broker.position_history = [{"exitPrice": exit_px}]
                broker.fill_history = [{"commission": 0.90}, {"commission": 0.90}]
                broker.quote = {"symbol": "MNQZ6", "lastPrice": exit_px, "bidPrice": exit_px, "askPrice": exit_px + 0.25}
                gross = (exit_px - active[0]["entry_price"]) * 2.0
                broker.net_liq = round(5000.0 + gross - 1.80, 2)
                broker.realized_pnl = round(gross - 1.80, 2)
                broker.day_pnl = broker.realized_pnl

                mon_res = engine.monitor_tick(now=now_et + timedelta(minutes=8))
                self.assertEqual(mon_res["closed_trades_synced"], 1)
                closed = dbmod.get_closed_trades(con)
                self.assertEqual(len(closed), 1)
                self.assertAlmostEqual(closed[0]["fees_usd"], 1.80, places=2)
                self.assertAlmostEqual(closed[0]["net_pnl"], round(gross - 1.80, 2), places=2)
                self.assertIn("VWAP", closed[0]["lesson_plain"])

                # 4. EOD review evolves v1 -> v2, archives both, and rollback restores v1 cleanly!
                eod = engine.run_eod_review(now=datetime(2026, 11, 24, 16, 15, tzinfo=ET_TZ))
                self.assertTrue(eod["evolved"])
                self.assertEqual(eod["playbook_version"], 2)
                self.assertTrue((cfg.playbook_history_dir / "v1.json").is_file())
                self.assertTrue((cfg.playbook_history_dir / "v2.json").is_file())

                restored = pbmod.rollback_playbook(cfg, con, 1)
                self.assertEqual(restored["version"], 1)
                self.assertEqual(pbmod.load_active_playbook(cfg)["version"], 1)

                # 5. Playbook validation clamps dangerous AI proposals
                bad = _sample_playbook(3)
                bad["global_rules"]["default_qty"] = 10
                bad["global_rules"]["min_net_rr"] = 0.2
                clamped = pbmod.validate_and_clamp_playbook(bad, rails=HardSafetyRails())
                self.assertEqual(clamped["global_rules"]["default_qty"], 2)
                self.assertEqual(clamped["global_rules"]["min_net_rr"], 1.5)

    def test_crashed_ai_call_does_not_burn_daily_quota_and_structured_output_priority(self) -> None:
        # 1. `parse_structured_json` extracts structured JSON cleanly from fenced text
        fenced = '```json\n{"decision": "pass", "thesis": "Choppiness.", "counterthesis": "None."}\n```'
        parsed = parse_structured_json(fenced, required_keys=("decision", "thesis"))
        self.assertEqual(parsed["decision"], "pass")

        # 2. Crashed AI call records decision='error' and does NOT increment count_ai_evals_today
        with tempfile.TemporaryDirectory() as tmp:
            _, con, broker, _, _ = self._make_env(tmp)
            with contextlib.closing(con):
                cfg = Config(
                    project_root=Path(tmp),
                    db_path=Path(tmp) / "data" / "mnq.db",
                    playbook_path=Path(tmp) / "strategy_playbook.json",
                    playbook_history_dir=Path(tmp) / "playbook_history",
                    telegram_enabled=False,
                )
                now_et = datetime(2026, 11, 24, 10, 15, tzinfo=ET_TZ)
                b1, b5, b15, q = _make_bullish_vwap_pullback_bars(now_et)
                broker.bars_1m, broker.bars_5m, broker.bars_15m, broker.quote = b1, b5, b15, q
                crash_engine = MNQTradingEngine(
                    cfg, con, broker=broker, brain=_FakeBrain(entry_response=BrainError("timeout")), send_alerts=False
                )
                res = crash_engine.scan_tick(now=now_et)
                self.assertEqual(res["scan"], "ai_error")
                self.assertEqual(dbmod.count_ai_evals_today(con, "2026-11-24"), 0)

    def test_scanner_blocks_extended_vwap_chase_and_wrong_color_sweep(self) -> None:
        from mnq_agent import indicators

        now_et = datetime(2026, 11, 25, 14, 55, tzinfo=ET_TZ)
        b1, b5, b15, q = _make_bullish_vwap_pullback_bars(now_et)
        pb = _sample_playbook(2)
        pb["setups"][0]["params"]["pullback_atr_mult"] = 0.45

        # 1. Giant 135-pt spike candle touches VWAP low but closes +100 pts away -> MUST NOT trigger pullback!
        b5[-2]["high"] = 26890.0
        b5[-2]["close"] = 26880.0
        q_chase = {"symbol": "MNQZ6", "lastPrice": 26880.0, "bidPrice": 26879.75, "askPrice": 26880.25}
        _, cands = indicators.scan_playbook_setups(pb, b1, b5, b15, q_chase, now_et)
        self.assertEqual(cands, [])

        # 2. Liquidity sweep short on a GREEN candle with positive buying delta -> MUST NOT trigger!
        pb_sweep = _sample_playbook(2)
        pb_sweep["setups"] = [
            {
                **pb["setups"][0],
                "id": "sweep_test",
                "family": "liquidity_sweep_reversal",
                "min_vol_ratio": 0.4,
            }
        ]
        b1_s, b5_s, b15_s, q_s = _make_bullish_vwap_pullback_bars(now_et)
        swing_hi = max(float(x["high"]) for x in b5_s[-16:-2])
        # Sweeps above swing_hi with big upper wick, but closes GREEN on positive delta
        b5_s[-2]["open"] = swing_hi - 10.0
        b5_s[-2]["close"] = swing_hi - 2.0
        b5_s[-2]["high"] = swing_hi + 20.0
        b5_s[-2]["low"] = swing_hi - 12.0
        b5_s[-2]["upVolume"] = 1800
        b5_s[-2]["downVolume"] = 1400
        _, sweep_green = indicators.scan_playbook_setups(pb_sweep, b1_s, b5_s, b15_s, q_s, now_et)
        self.assertEqual(sweep_green, [])

        # Flip to RED close with negative selling delta -> SHOULD trigger Short!
        b5_s[-2]["open"] = swing_hi - 2.0
        b5_s[-2]["close"] = swing_hi - 10.0
        b5_s[-2]["upVolume"] = 1400
        b5_s[-2]["downVolume"] = 1800
        _, sweep_red = indicators.scan_playbook_setups(pb_sweep, b1_s, b5_s, b15_s, q_s, now_et)
        self.assertEqual(len(sweep_red), 1)
        self.assertEqual(sweep_red[0].direction, "Short")


class TestCrossPlatformSafetyAndBrain(unittest.TestCase):
    def test_exclusive_file_lock_blocks_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "nested" / ".test.lock"
            with exclusive_file_lock(lock_path, timeout_seconds=1.0):
                with self.assertRaises(FileLockTimeoutError):
                    with exclusive_file_lock(lock_path, timeout_seconds=0.1):
                        pass
            # After release, re-acquiring succeeds immediately
            with exclusive_file_lock(lock_path, timeout_seconds=0.5):
                pass

    def test_config_from_env_uses_safe_defaults_and_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = Config.from_env()
            self.assertEqual(cfg.account_name, "DEMO_ACCOUNT_ID")
            self.assertEqual(cfg.analyst_model, "gemini-4-hydrogen")
            self.assertEqual(cfg.reflection_model, "gemini-3.5-flash-lite")
            self.assertEqual(cfg.evolution_model, "gemini-4-argon")
            self.assertIsNone(cfg.telegram_env_path)
            self.assertEqual(cfg.dashboard_url, "")
            self.assertIsNone(cfg.gemini_api_key)

        env_overrides = {
            "NT_DEMO_ACCOUNT": "DEMO_OVERRIDE_99",
            "TELEGRAM_ENV_PATH": "/tmp/telegram.env",
            "DASHBOARD_URL": "https://dashboard.example.test/#mnq",
            "ANALYST_MODEL": "gemini-4-argon",
            "REFLECTION_MODEL": "gemini-3.5-flash-lite",
            "EVOLUTION_MODEL": "gemini-4-carbon",
            "GEMINI_API_KEY": "test-key-123",
        }
        with patch.dict(os.environ, env_overrides, clear=True):
            cfg2 = Config.from_env()
            self.assertEqual(cfg2.account_name, "DEMO_OVERRIDE_99")
            self.assertEqual(cfg2.telegram_env_path, Path("/tmp/telegram.env"))
            self.assertEqual(cfg2.dashboard_url, "https://dashboard.example.test/#mnq")
            self.assertEqual(cfg2.analyst_model, "gemini-4-argon")
            self.assertEqual(cfg2.reflection_model, "gemini-3.5-flash-lite")
            self.assertEqual(cfg2.evolution_model, "gemini-4-carbon")
            self.assertEqual(cfg2.gemini_api_key, "test-key-123")

    def test_parse_structured_json_rejects_malformed_and_missing_keys(self) -> None:
        for bad in ("", "   ", "not json", "[1, 2, 3]", '"just a string"'):
            with self.assertRaises(BrainError, msg=f"Should reject {bad!r}"):
                parse_structured_json(bad)

        with self.assertRaises(BrainError):
            parse_structured_json('{"decision": "pass"}', required_keys=("decision", "thesis"))

        ok = parse_structured_json('{"decision": "pass", "thesis": "Low volume chop."}', required_keys=("decision", "thesis"))
        self.assertEqual(ok["decision"], "pass")

    def test_gemini_brain_missing_key_raises_brain_error(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = Config.from_env()
            brain = GeminiInteractionsBrain(cfg)
            with self.assertRaises(BrainError):
                brain.generate_morning_brief({"trade_date": "2026-11-24"})

    def test_gemini_brain_uses_interactions_api_with_schema(self) -> None:
        cfg = Config(analyst_model="gemini-4-hydrogen")
        payload = {
            "decision": "pass",
            "qty": None,
            "entry_price": None,
            "stop_price": None,
            "target_price": None,
            "confidence": "medium",
            "thesis": "Waiting for cleaner VWAP acceptance before committing risk.",
            "counterthesis": "Immediate breakout could leave entry behind.",
        }
        stub_client = MagicMock()
        stub_client.interactions.create.return_value = SimpleNamespace(
            output_text=json.dumps(payload)
        )
        brain = GeminiInteractionsBrain(cfg, client=stub_client)
        res = brain.evaluate_entry_setup({"symbol": "MNQZ6"})
        self.assertEqual(res["decision"], "pass")
        self.assertIn("_latency_ms", res)

        stub_client.interactions.create.assert_called_once()
        _, kwargs = stub_client.interactions.create.call_args
        self.assertEqual(kwargs["model"], cfg.analyst_model)
        self.assertIs(kwargs["store"], False)
        self.assertEqual(
            kwargs["response_format"],
            {
                "type": "text",
                "mime_type": "application/json",
                "schema": ENTRY_GATE_SCHEMA,
            },
        )

    def test_mock_brain_satisfies_protocol(self) -> None:
        brain = MockBrain()
        brief = brain.generate_morning_brief({"trade_date": "2026-11-24"})
        for key in ("macro_bias", "volatility_regime", "summary_plain", "key_risks"):
            self.assertIn(key, brief)

        gate = brain.evaluate_entry_setup({"symbol": "MNQZ6"})
        for key in ("decision", "qty", "entry_price", "stop_price", "target_price", "confidence", "thesis", "counterthesis"):
            self.assertIn(key, gate)
        self.assertEqual(gate["decision"], "pass")

        lesson = brain.generate_trade_lesson({"symbol": "MNQZ6"})
        for key in ("lesson_plain", "execution_grade"):
            self.assertIn(key, lesson)

        v1 = brain.bootstrap_playbook_v1({"symbol": "MNQZ6"})
        for key in ("summary", "changelog", "global_rules", "setups"):
            self.assertIn(key, v1)
        pbmod.validate_and_clamp_playbook(v1, rails=HardSafetyRails())

        review = brain.review_and_evolve_playbook({"trade_date": "2026-11-24"})
        for key in ("eod_summary_plain", "should_evolve", "evolution_reason", "next_playbook"):
            self.assertIn(key, review)
        self.assertFalse(review["should_evolve"])

    def test_example_playbook_validates_cleanly(self) -> None:
        example_path = Path(__file__).resolve().parent.parent / "strategy_playbook.example.json"
        self.assertTrue(example_path.is_file(), f"Missing {example_path}")
        raw = json.loads(example_path.read_text(encoding="utf-8"))
        validated = pbmod.validate_and_clamp_playbook(raw, rails=HardSafetyRails())
        self.assertEqual(validated["global_rules"]["default_qty"], 1)
        self.assertGreaterEqual(validated["global_rules"]["min_net_rr"], 1.8)
        self.assertGreaterEqual(len(validated["setups"]), 1)

    def test_db_file_lock_yields_bool_and_preserves_body_exceptions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "db.lock"
            with dbmod.file_lock(lock_path, wait_seconds=0.5) as locked:
                self.assertTrue(locked)
                with dbmod.file_lock(lock_path, wait_seconds=0.05) as contended:
                    self.assertFalse(contended)

            with self.assertRaises(ValueError):
                with dbmod.file_lock(lock_path, wait_seconds=0.5) as locked:
                    self.assertTrue(locked)
                    raise ValueError("inner failure")

    def test_gemini_brain_retries_once_then_succeeds_or_raises(self) -> None:
        cfg = Config(reflection_model="gemini-3.5-flash-lite")
        stub_client = MagicMock()
        stub_client.interactions.create.side_effect = [
            RuntimeError("transient"),
            SimpleNamespace(
                output_text=json.dumps(
                    {"lesson_plain": "Waiting for candle close avoided whipsaw.", "execution_grade": "A"}
                )
            ),
        ]
        brain = GeminiInteractionsBrain(cfg, client=stub_client)
        lesson = brain.generate_trade_lesson({"symbol": "MNQZ6"})
        self.assertEqual(lesson["execution_grade"], "A")
        self.assertEqual(stub_client.interactions.create.call_count, 2)

        failing_client = MagicMock()
        failing_client.interactions.create.side_effect = [RuntimeError("err1"), RuntimeError("err2")]
        failing_brain = GeminiInteractionsBrain(cfg, client=failing_client)
        with self.assertRaises(BrainError):
            failing_brain.generate_trade_lesson({"symbol": "MNQZ6"})
        self.assertEqual(failing_client.interactions.create.call_count, 2)

    def test_notifier_credentials_env_first_and_file_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "tg.env"
            env_file.write_text('TELEGRAM_BOT_TOKEN="file-tok"\nTELEGRAM_CHAT_ID="file-chat"\n', encoding="utf-8")

            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(notifier.load_telegram_credentials(None), ("", ""))
                self.assertEqual(notifier.load_telegram_credentials(env_file), ("file-tok", "file-chat"))

            with patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "env-tok", "TELEGRAM_CHAT_ID": "env-chat"},
                clear=True,
            ):
                self.assertEqual(notifier.load_telegram_credentials(env_file), ("env-tok", "env-chat"))


if __name__ == "__main__":
    unittest.main()
