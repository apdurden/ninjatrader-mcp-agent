"""Command-line interface for the NinjaTrader MNQ Demo Trading Agent.

Commands:
    init          Initialize SQLite DB and verify Demo contract/connectivity
    bootstrap-v1  Have Gemini inspect live MNQ data and author strategy_playbook.json v1
    morning-brief Fetch economic calendar + RSS headlines and publish pre-market macro brief
    monitor       Fast deterministic safety, flatten, and MAE/MFE monitor tick (0 LLM calls)
    scan          Full RTH scan: safety -> deterministic playbook triggers -> Gemini -> Demo bracket
    flatten       Immediate Demo flatten + cancel all working orders
    evolve        End-of-Day summary + quantitative review + optional playbook evolution
    status        Print current account, session, safety, and playbook status
    review        Print quantitative performance breakdowns and recent plain-English lessons
    rollback      Roll back strategy_playbook.json to a prior archived version
    resume        Explicitly clear a manual/drawdown pause flag
    smoke-test    Run safe Demo bracket placement/cancellation + Telegram verification
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from typing import Any

from . import db as dbmod
from . import learning
from . import playbook as pbmod
from .calendar_guard import get_session_status
from .config import Config
from .engine import MNQTradingEngine


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m mnq_agent.cli")
    parser.add_argument("--no-telegram", action="store_true", help="Disable Telegram alerts for this run")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize DB and verify Demo connectivity & front-month MNQ")
    sub.add_parser("bootstrap-v1", help="Author strategy_playbook.json v1 from live MNQ data")

    p_mb = sub.add_parser("morning-brief", help="Generate pre-market macro brief and Tier-1 blackouts")
    p_mb.add_argument("--no-rss", action="store_true", help="Skip external RSS headline fetch")

    sub.add_parser("monitor", help="Fast deterministic safety & MAE/MFE monitor tick")
    sub.add_parser("scan", help="Full RTH scan tick")

    p_flat = sub.add_parser("flatten", help="Emergency flatten all positions and cancel working orders")
    p_flat.add_argument("--reason", default="Manual flatten requested via CLI")

    p_evo = sub.add_parser("evolve", help="Run End-of-Day performance review and optional playbook evolution")
    p_evo.add_argument("--no-evolve", action="store_true", help="Summarize day without updating playbook")

    sub.add_parser("status", help="Show account, safety, session, and playbook status")
    sub.add_parser("review", help="Show quantitative performance breakdowns & lessons")

    p_rb = sub.add_parser("rollback", help="Roll back active playbook to a prior version")
    p_rb.add_argument("version", type=int, help="Target version integer (e.g. 1)")

    sub.add_parser("resume", help="Clear manual/drawdown pause flag after user review")
    sub.add_parser("smoke-test", help="Verify live Demo bracket place/cancel & Telegram alert")

    args = parser.parse_args(argv)
    cfg = Config.from_env()
    cfg.ensure_dirs()
    send_alerts = False if args.no_telegram else cfg.telegram_enabled
    with contextlib.closing(dbmod.init_db(cfg.db_path)) as con:
        return _dispatch_cli(args, cfg, con, send_alerts)


def _dispatch_cli(
    args: argparse.Namespace,
    cfg: Config,
    con: Any,
    send_alerts: bool,
) -> int:

    if args.cmd == "status":
        session = get_session_status(None, cfg.rails)
        state = dbmod.get_all_state(con)
        pb_info: dict[str, Any] = {"installed": cfg.playbook_path.is_file()}
        if cfg.playbook_path.is_file():
            try:
                pb = pbmod.load_active_playbook(cfg)
                pb_info.update(
                    {
                        "version": f"v{pb['version']}",
                        "summary": pb["summary"],
                        "enabled_setups": [s["id"] for s in pb["setups"] if s["enabled"]],
                    }
                )
            except Exception as exc:
                pb_info["error"] = str(exc)
        _print_json(
            {
                "account": cfg.account_name,
                "environment": cfg.rails.environment,
                "session": {
                    "trade_date": session.trade_date,
                    "time_et": session.now_et.strftime("%Y-%m-%d %H:%M ET"),
                    "is_rth_open": session.is_rth_open,
                    "is_entry_window_open": session.is_entry_window_open,
                    "should_hard_flatten": session.should_hard_flatten,
                    "reason": session.reason,
                },
                "state": state,
                "active_trades": dbmod.get_active_trades(con),
                "playbook": pb_info,
            }
        )
        return 0

    if args.cmd == "review":
        _print_json(learning.build_performance_report(con))
        return 0

    if args.cmd == "rollback":
        restored = pbmod.rollback_playbook(cfg, con, args.version)
        _print_json({"rolled_back_to": f"v{restored['version']}", "summary": restored["summary"]})
        return 0

    if args.cmd == "resume":
        dbmod.set_state(con, "paused", "0")
        dbmod.set_state(con, "pause_reason", "")
        dbmod.log_event(con, "manual_resume", "User cleared pause flag via CLI.")
        _print_json({"resumed": True})
        return 0

    wait_sec = 3.0 if args.cmd == "monitor" else 30.0
    with dbmod.file_lock(cfg.lock_path, wait_seconds=wait_sec) as locked:
        if not locked:
            _print_json({"status": "busy", "command": args.cmd})
            return 0

        engine = MNQTradingEngine(cfg, con, send_alerts=send_alerts)

        if args.cmd == "init":
            session = get_session_status(None, cfg.rails)
            profile = engine.broker.get_user_profile()
            portfolio = engine.broker.get_portfolio(cfg.account_name)
            contract = engine.ensure_active_contract(session.now_et, force_refresh=True)
            net_liq, day_pnl = engine._record_daily_snapshot(session.trade_date, portfolio)
            _print_json(
                {
                    "initialized": True,
                    "account": cfg.account_name,
                    "active_contract": contract,
                    "net_liq": net_liq,
                    "day_pnl": day_pnl,
                    "accounts_in_profile": profile.get("accounts"),
                    "db_path": str(cfg.db_path),
                }
            )
            return 0

        if args.cmd == "bootstrap-v1":
            pb = engine.bootstrap_playbook_v1()
            _print_json(pb)
            return 0

        if args.cmd == "morning-brief":
            _print_json(engine.run_morning_brief(fetch_rss=not args.no_rss))
            return 0

        if args.cmd == "monitor":
            _print_json(engine.monitor_tick())
            return 0

        if args.cmd == "scan":
            _print_json(engine.scan_tick())
            return 0

        if args.cmd == "flatten":
            _print_json(engine.emergency_flatten(args.reason, title="MANUAL FLATTEN"))
            return 0

        if args.cmd == "evolve":
            _print_json(engine.run_eod_review(allow_evolve=not args.no_evolve))
            return 0

        if args.cmd == "smoke-test":
            _print_json(engine.run_demo_smoke_test())
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
