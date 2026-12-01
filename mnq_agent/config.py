"""Immutable hard risk rails and project configuration for the MNQ Demo Agent.

Nothing in `strategy_playbook.json` or Gemini outputs can weaken these limits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class HardSafetyRails:
    """Non-negotiable Python-enforced safety cage (AI cannot override)."""

    # Strictly Demo MNQ only
    environment: str = "demo"
    product_root: str = "MNQ"
    exchange: str = "CME"
    point_value: float = 2.0
    tick_size: float = 0.25
    tick_value: float = 0.50

    # Real NinjaTrader Demo MNQ fees verified via estimate_order ($0.90/side = $1.80 RT)
    round_trip_fee_per_contract: float = 1.80
    slippage_ticks_per_side: int = 1  # Conservative 1-tick ($0.50) slippage buffer/side

    # Capital & Loss Limits
    starting_balance_usd: float = 5000.0
    daily_loss_limit_usd: float = 250.0  # Flatten + lockout when day P&L <= -$250
    drawdown_floor_pct: float = 0.20  # 20% total drawdown -> $4,000 floor -> pause
    max_contracts: int = 2  # Max total net exposure across positions + working entries
    max_concurrent_positions: int = 1  # Keep 1 clean bracket lifecycle at a time in v1
    max_trade_stop_usd: float = 90.0  # Stop risk before fees/slippage (leaves buffer under $100 broker cap)
    hard_max_trade_risk_usd: float = 98.0  # Worst-case incl. fees + slippage must stay <= $98 (< $100 cap)
    min_stop_points: float = 4.0  # Avoid instant MNQ tick-noise stop-outs
    min_net_rr: float = 1.50  # Minimum reward:risk AFTER fees & slippage

    # Session & Overnight Protection (America/New_York)
    rth_open_hour: int = 9
    rth_open_minute: int = 30
    rth_close_hour: int = 16
    rth_close_minute: int = 0
    early_close_hour: int = 13
    early_close_minute: int = 0
    no_new_entries_minutes_before_close: int = 15  # 3:45 PM ET normal / 12:45 PM ET early close
    hard_flatten_minutes_before_close: int = 5  # 3:55 PM ET normal / 12:55 PM ET early close

    # Macro Event Blackout Floors
    min_macro_blackout_before_min: int = 5
    min_macro_blackout_after_min: int = 5
    tier1_major_blackout_before_min: int = 10  # FOMC / CPI / NFP
    tier1_major_blackout_after_min: int = 10

    @property
    def drawdown_floor_equity(self) -> float:
        return round(self.starting_balance_usd * (1.0 - self.drawdown_floor_pct), 2)

    @property
    def slippage_usd_round_trip_per_contract(self) -> float:
        return self.slippage_ticks_per_side * 2 * self.tick_value

    @property
    def estimated_cost_per_contract(self) -> float:
        return self.round_trip_fee_per_contract + self.slippage_usd_round_trip_per_contract


@dataclass(frozen=True)
class Config:
    project_root: Path = PROJECT_ROOT
    account_name: str = "DEMO_ACCOUNT_ID"
    db_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "mnq.db")
    lock_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / ".mnq_engine.lock")
    token_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "nt_demo_oauth.json")
    playbook_path: Path = field(default_factory=lambda: PROJECT_ROOT / "strategy_playbook.json")
    playbook_history_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "playbook_history")
    telegram_env_path: Path | None = None
    dashboard_url: str = ""

    # Gemini Interactions API models (`google-genai >= 3.5.0`)
    analyst_model: str = "gemini-4-hydrogen"  # Fast, balanced for live MNQ intraday entries
    reflection_model: str = "gemini-3.5-flash-lite"  # Concise plain-English post-trade lessons
    evolution_model: str = "gemini-4-argon"  # Deep reasoning for EOD/v1 strategy design
    gemini_api_key: str | None = None
    ai_timeout_seconds: int = 60
    evolution_timeout_seconds: int = 180
    max_ai_evals_per_day: int = 24
    working_limit_expiry_minutes: int = 20
    evolution_trade_interval: int = 12  # Trigger evolution review every N trades (and EOD)
    telegram_enabled: bool = True

    rails: HardSafetyRails = field(default_factory=HardSafetyRails)

    @classmethod
    def from_env(cls) -> Config:
        """Create configuration from environment variables with safe defaults."""
        tg_env_raw = os.environ.get("TELEGRAM_ENV_PATH", "").strip()
        api_key_raw = os.environ.get("GEMINI_API_KEY", "").strip()
        tg_enabled_raw = os.environ.get("TELEGRAM_ENABLED", "").strip().lower()
        tg_enabled = tg_enabled_raw not in {"0", "false", "no", "off"} if tg_enabled_raw else True
        return cls(
            account_name=os.environ.get("NT_DEMO_ACCOUNT", "").strip() or "DEMO_ACCOUNT_ID",
            telegram_env_path=Path(tg_env_raw) if tg_env_raw else None,
            dashboard_url=os.environ.get("DASHBOARD_URL", "").strip(),
            analyst_model=os.environ.get("ANALYST_MODEL", "").strip() or "gemini-4-hydrogen",
            reflection_model=os.environ.get("REFLECTION_MODEL", "").strip() or "gemini-3.5-flash-lite",
            evolution_model=os.environ.get("EVOLUTION_MODEL", "").strip() or "gemini-4-argon",
            gemini_api_key=api_key_raw or None,
            telegram_enabled=tg_enabled,
        )

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.playbook_history_dir.mkdir(parents=True, exist_ok=True)
