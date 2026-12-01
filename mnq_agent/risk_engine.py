"""Immutable Python Hard Safety Cage for the MNQ Demo Agent.

All orders and live account states pass through this module before touching the broker.
No playbook setting or Gemini response can bypass these checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .calendar_guard import SessionStatus, active_macro_blackout
from .config import HardSafetyRails


def round_to_tick(price: float, tick_size: float = 0.25) -> float:
    return round(round(price / tick_size) * tick_size, 4)


@dataclass(frozen=True)
class AccountHealthDecision:
    action: str  # "ok" | "flatten_and_lockout" | "pause_account" | "flatten_for_close"
    reason: str
    net_liq: float
    day_total_pnl: float
    daily_loss_remaining: float
    open_contracts: int
    working_orders_count: int


@dataclass(frozen=True)
class EntryProposal:
    symbol: str
    direction: str  # "Long" | "Short"
    order_type: str  # "Market" | "Limit"
    qty: int
    entry_price: float  # Live ask/bid reference for Market, exact price for Limit
    stop_price: float
    target_price: float
    setup_id: str
    playbook_version: int
    thesis: str
    min_playbook_rr: float = 1.50
    environment: str = "demo"


@dataclass(frozen=True)
class ValidatedBracketOrder:
    symbol: str
    action: str  # "Buy" | "Sell"
    direction: str  # "Long" | "Short"
    order_type: str  # "Market" | "Limit"
    time_in_force: str  # "Day"
    qty: int
    entry_price: float
    limit_price: float | None
    stop_price: float
    target_price: float
    stop_offset_pts: float  # Signed delta (Long < 0, Short > 0)
    target_offset_pts: float  # Signed delta (Long > 0, Short < 0)
    stop_risk_usd: float
    fees_usd: float
    slippage_usd: float
    worst_case_risk_usd: float
    expected_net_reward_usd: float
    net_rr: float

    def to_place_order_args(self, account: str) -> dict[str, Any]:
        args: dict[str, Any] = {
            "account": account,
            "symbol": self.symbol,
            "action": self.action,
            "quantity": self.qty,
            "orderType": self.order_type,
            "timeInForce": self.time_in_force,
            "brackets": [
                {
                    "qty": self.qty,
                    "profitTarget": self.target_offset_pts,
                    "stopLoss": self.stop_offset_pts,
                }
            ],
        }
        if self.order_type == "Limit" and self.limit_price is not None:
            args["price"] = self.limit_price
        return args


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    reasons: list[str]
    order: ValidatedBracketOrder | None = None


def _portfolio_open_contracts(portfolio: dict[str, Any]) -> int:
    total = 0
    for pos in portfolio.get("positions") or []:
        qty = abs(int(pos.get("netPos") or pos.get("qty") or pos.get("quantity") or 0))
        total += qty
    return total


def _portfolio_working_entry_contracts(portfolio: dict[str, Any]) -> int:
    """Count non-exit working contracts (conservatively counts all if open pos == 0)."""
    open_pos = _portfolio_open_contracts(portfolio)
    working = portfolio.get("workingOrders") or []
    if open_pos > 0:
        # Assume working orders while positioned are protective OCO legs unless excess
        return 0
    total = 0
    for ord_row in working:
        total += abs(int(ord_row.get("orderQty") or ord_row.get("qty") or ord_row.get("quantity") or 0))
    return total


def compute_effective_day_pnl(
    portfolio: dict[str, Any],
    local_day_realized_net: float = 0.0,
) -> tuple[float, float, float]:
    """Return (net_liq, conservative_day_total_pnl, daily_loss_remaining)."""
    acct = portfolio.get("account") or {}
    net_liq = float(acct.get("netLiq") or acct.get("cashBalance") or 0.0)
    broker_day_pnl = float(acct.get("dayPnL") or 0.0)
    open_pnl = float(acct.get("openPnL") or 0.0)
    realized_pnl = float(acct.get("realizedPnL") or 0.0)

    # Check broker's explicit dailyLoss counter if present
    dl = acct.get("dailyLoss") or {}
    broker_dl_current = float(dl.get("current") or 0.0)  # Usually positive loss or negative PnL
    broker_dl_signed = -abs(broker_dl_current) if broker_dl_current > 0 else broker_dl_current

    candidates = [
        broker_day_pnl,
        realized_pnl + open_pnl,
        local_day_realized_net + open_pnl,
    ]
    if broker_dl_signed < 0:
        candidates.append(broker_dl_signed)

    conservative_day_pnl = round(min(candidates), 2)
    return net_liq, conservative_day_pnl, open_pnl


def evaluate_account_health(
    portfolio: dict[str, Any],
    session: SessionStatus,
    *,
    local_day_realized_net: float = 0.0,
    rails: HardSafetyRails | None = None,
) -> AccountHealthDecision:
    """Check immutable account-level circuit breakers before any action."""
    r = rails or HardSafetyRails()
    net_liq, day_total_pnl, _ = compute_effective_day_pnl(
        portfolio, local_day_realized_net=local_day_realized_net
    )
    open_contracts = _portfolio_open_contracts(portfolio)
    working_count = len(portfolio.get("workingOrders") or [])
    daily_loss_remaining = round(r.daily_loss_limit_usd + day_total_pnl, 2)

    # 1. Total Account Drawdown Circuit Breaker (<= $4,000 -> auto-pause until user review)
    if net_liq > 0 and net_liq <= r.drawdown_floor_equity:
        return AccountHealthDecision(
            action="pause_account",
            reason=(
                f"Account equity ${net_liq:,.2f} breached the 20% drawdown floor "
                f"(${r.drawdown_floor_equity:,.2f}) — auto-flattening and pausing until manual review."
            ),
            net_liq=net_liq,
            day_total_pnl=day_total_pnl,
            daily_loss_remaining=daily_loss_remaining,
            open_contracts=open_contracts,
            working_orders_count=working_count,
        )

    # 2. Hard Daily Loss Kill-Switch (<= -$250 -> auto-flatten + lock out rest of day)
    if day_total_pnl <= -r.daily_loss_limit_usd:
        return AccountHealthDecision(
            action="flatten_and_lockout",
            reason=(
                f"Daily P&L (${day_total_pnl:+,.2f}) reached the -${r.daily_loss_limit_usd:,.2f} "
                "daily loss limit — auto-flattening and locking out new entries until next RTH open."
            ),
            net_liq=net_liq,
            day_total_pnl=day_total_pnl,
            daily_loss_remaining=max(0.0, daily_loss_remaining),
            open_contracts=open_contracts,
            working_orders_count=working_count,
        )

    # 3. Hard Pre-Close / Overnight Flatten Guard (no overnight or holiday/weekend holds!)
    if session.should_hard_flatten and (open_contracts > 0 or working_count > 0):
        return AccountHealthDecision(
            action="flatten_for_close",
            reason=(
                f"{session.reason} — auto-flattening {open_contracts} open contract(s) "
                f"and cancelling {working_count} working order(s) to prevent overnight margin holds."
            ),
            net_liq=net_liq,
            day_total_pnl=day_total_pnl,
            daily_loss_remaining=daily_loss_remaining,
            open_contracts=open_contracts,
            working_orders_count=working_count,
        )

    return AccountHealthDecision(
        action="ok",
        reason="Account health within all hard safety limits",
        net_liq=net_liq,
        day_total_pnl=day_total_pnl,
        daily_loss_remaining=daily_loss_remaining,
        open_contracts=open_contracts,
        working_orders_count=working_count,
    )


def validate_entry_order(
    proposal: EntryProposal,
    portfolio: dict[str, Any],
    active_contract: str,
    session: SessionStatus,
    *,
    bot_state: dict[str, str] | None = None,
    blackout_windows: list[dict[str, Any]] | None = None,
    local_day_realized_net: float = 0.0,
    rails: HardSafetyRails | None = None,
) -> ValidationResult:
    """Validate a proposed MNQ bracket order against EVERY immutable hard safety rail."""
    r = rails or HardSafetyRails()
    state = bot_state or {}
    reasons: list[str] = []

    # 1. Environment & Instrument locks
    if proposal.environment != "demo":
        reasons.append("non_demo_environment_blocked")
    if not proposal.symbol.upper().startswith(r.product_root) or proposal.symbol.upper() != active_contract.upper():
        reasons.append(f"instrument_must_be_active_front_month_{active_contract}")

    # 2. Bot pause / daily lockout / account health
    if state.get("paused") == "1":
        reasons.append(f"account_paused:{state.get('pause_reason') or 'manual_review_required'}")
    if state.get("daily_lockout_date") == session.trade_date:
        reasons.append("daily_loss_lockout_active_today")

    health = evaluate_account_health(
        portfolio,
        session,
        local_day_realized_net=local_day_realized_net,
        rails=r,
    )
    if health.action != "ok":
        reasons.append(f"account_health_{health.action}")

    # 3. Session, Holiday & Tier-1 Macro Blackout guards
    if not session.is_trading_day:
        reasons.append(f"market_closed:{session.holiday_name or 'non_trading_day'}")
    elif not session.is_rth_open:
        reasons.append("outside_us_rth_session")
    elif not session.is_entry_window_open:
        reasons.append("inside_pre_close_no_new_entries_window")

    hit_blackout = active_macro_blackout(blackout_windows or [], now=session.now_et)
    if hit_blackout is not None:
        reasons.append(f"macro_blackout:{hit_blackout.get('event_name', 'tier1_event')}")

    # 4. Exposure & Position Limits (max 2 MNQ contracts total, max 1 open trade at a time)
    open_contracts = _portfolio_open_contracts(portfolio)
    working_entries = _portfolio_working_entry_contracts(portfolio)
    if proposal.qty < 1 or proposal.qty > r.max_contracts:
        reasons.append(f"qty_out_of_bounds_1_to_{r.max_contracts}")
    if open_contracts > 0:
        reasons.append("existing_open_position_active")
    if working_entries > 0:
        reasons.append("existing_working_entry_order_active")
    if open_contracts + working_entries + proposal.qty > r.max_contracts:
        reasons.append(f"exceeds_max_exposure_{r.max_contracts}_contracts")

    # 5. Order Type & Direction checks
    if proposal.direction not in ("Long", "Short"):
        reasons.append("invalid_direction")
    if proposal.order_type not in ("Market", "Limit"):
        reasons.append("invalid_order_type")

    # 6. Mandatory Bracket Geometry & Tick Alignment
    entry = round_to_tick(float(proposal.entry_price), r.tick_size)
    stop = round_to_tick(float(proposal.stop_price), r.tick_size)
    target = round_to_tick(float(proposal.target_price), r.tick_size)

    if entry <= 0 or stop <= 0 or target <= 0:
        reasons.append("missing_or_non_positive_bracket_prices")
        return ValidationResult(ok=False, reasons=reasons)

    if proposal.direction == "Long":
        action = "Buy"
        stop_offset = round_to_tick(stop - entry, r.tick_size)  # Must be negative
        target_offset = round_to_tick(target - entry, r.tick_size)  # Must be positive
        if stop >= entry or target <= entry:
            reasons.append("invalid_long_bracket_ordering")
    else:
        action = "Sell"
        stop_offset = round_to_tick(stop - entry, r.tick_size)  # Must be positive
        target_offset = round_to_tick(target - entry, r.tick_size)  # Must be negative
        if stop <= entry or target >= entry:
            reasons.append("invalid_short_bracket_ordering")

    stop_pts = abs(stop_offset)
    target_pts = abs(target_offset)
    if stop_pts < r.min_stop_points:
        reasons.append(f"stop_too_tight_min_{r.min_stop_points}_pts")

    # 7. Honest Cost Accounting, Per-Trade Risk Cap & Daily Remaining Budget
    qty = max(1, int(proposal.qty))
    stop_risk_usd = round(stop_pts * r.point_value * qty, 2)
    gross_reward_usd = round(target_pts * r.point_value * qty, 2)
    fees_usd = round(r.round_trip_fee_per_contract * qty, 2)
    slippage_usd = round(r.slippage_usd_round_trip_per_contract * qty, 2)
    worst_case_risk_usd = round(stop_risk_usd + fees_usd + slippage_usd, 2)
    expected_net_reward_usd = round(gross_reward_usd - fees_usd - slippage_usd, 2)

    if stop_risk_usd > r.max_trade_stop_usd:
        reasons.append(
            f"stop_risk_{stop_risk_usd:.2f}_exceeds_cap_{r.max_trade_stop_usd:.2f}"
        )
    if worst_case_risk_usd > r.hard_max_trade_risk_usd:
        reasons.append(
            f"worst_case_risk_{worst_case_risk_usd:.2f}_exceeds_hard_cap_{r.hard_max_trade_risk_usd:.2f}"
        )
    if worst_case_risk_usd > health.daily_loss_remaining:
        reasons.append(
            f"trade_risk_{worst_case_risk_usd:.2f}_exceeds_daily_remaining_{health.daily_loss_remaining:.2f}"
        )

    # 8. Minimum Net Reward:Risk (after real $1.80 RT fees + 2 ticks slippage)
    required_rr = max(r.min_net_rr, float(proposal.min_playbook_rr))
    net_rr = round(expected_net_reward_usd / worst_case_risk_usd, 3) if worst_case_risk_usd > 0 else 0.0
    if expected_net_reward_usd <= 0 or net_rr < required_rr:
        reasons.append(f"net_rr_{net_rr:.2f}_below_min_{required_rr:.2f}")

    if reasons:
        return ValidationResult(ok=False, reasons=reasons)

    validated = ValidatedBracketOrder(
        symbol=active_contract.upper(),
        action=action,
        direction=proposal.direction,
        order_type=proposal.order_type,
        time_in_force="Day",
        qty=qty,
        entry_price=entry,
        limit_price=entry if proposal.order_type == "Limit" else None,
        stop_price=stop,
        target_price=target,
        stop_offset_pts=stop_offset,
        target_offset_pts=target_offset,
        stop_risk_usd=stop_risk_usd,
        fees_usd=fees_usd,
        slippage_usd=slippage_usd,
        worst_case_risk_usd=worst_case_risk_usd,
        expected_net_reward_usd=expected_net_reward_usd,
        net_rr=net_rr,
    )
    return ValidationResult(ok=True, reasons=[], order=validated)
