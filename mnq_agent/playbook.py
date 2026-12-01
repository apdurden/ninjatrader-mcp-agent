"""Versioned `strategy_playbook.json` schema, validation, archival, and rollback.

Gemini owns the strategy parameters inside `strategy_playbook.json` (`v1`, `v2`, `v3`...),
while Python deterministically validates bounds against immutable hard safety rails.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from . import db as dbmod
from .config import Config, HardSafetyRails

SUPPORTED_FAMILIES = frozenset(
    {
        "vwap_pullback",
        "opening_range_breakout",
        "ema_trend_continuation",
        "liquidity_sweep_reversal",
        "vwap_mean_reversion",
    }
)

VALID_SESSIONS = frozenset(
    {
        "open_drive",
        "mid_morning",
        "lunch_chop",
        "afternoon",
        "power_hour",
    }
)

VALID_DIRECTIONS = frozenset({"long", "short", "both"})
VALID_ORDER_TYPES = frozenset({"Market", "Limit"})


class PlaybookValidationError(ValueError):
    """Raised when a proposed playbook fails deterministic structural or safety checks."""


def validate_and_clamp_playbook(
    raw: dict[str, Any],
    *,
    rails: HardSafetyRails | None = None,
) -> dict[str, Any]:
    """Validate playbook JSON and clamp any parameter that tries to weaken hard safety rails."""
    r = rails or HardSafetyRails()
    if not isinstance(raw, dict):
        raise PlaybookValidationError("Playbook root must be a JSON object")

    version = int(raw.get("version") or 1)
    if version < 1:
        raise PlaybookValidationError("Playbook version must be >= 1")

    summary = str(raw.get("summary") or "").strip()
    changelog = str(raw.get("changelog") or "").strip()
    if not summary:
        raise PlaybookValidationError("Playbook requires a plain-English `summary`")
    if not changelog:
        changelog = "Initial version" if version == 1 else "Updated strategy parameters"

    g = raw.get("global_rules") or {}
    if not isinstance(g, dict):
        raise PlaybookValidationError("`global_rules` must be an object")

    avoid_sessions = [
        str(s) for s in (g.get("avoid_session_buckets") or []) if str(s) in VALID_SESSIONS
    ]
    global_rules = {
        "opening_range_wait_minutes": max(0, min(45, int(g.get("opening_range_wait_minutes", 5)))),
        "avoid_session_buckets": sorted(set(avoid_sessions)),
        "max_trades_per_day": max(1, min(12, int(g.get("max_trades_per_day", 5)))),
        "cooldown_minutes_after_loss": max(5, min(90, int(g.get("cooldown_minutes_after_loss", 15)))),
        "cooldown_minutes_after_win": max(0, min(60, int(g.get("cooldown_minutes_after_win", 5)))),
        "min_net_rr": round(max(r.min_net_rr, min(5.0, float(g.get("min_net_rr", 1.8)))), 2),
        "default_qty": max(1, min(r.max_contracts, int(g.get("default_qty", 1)))),
        "max_spread_ticks": max(1, min(8, int(g.get("max_spread_ticks", 4)))),
    }

    raw_setups = raw.get("setups")
    if not isinstance(raw_setups, list) or not raw_setups:
        raise PlaybookValidationError("Playbook must define at least 1 setup in `setups`")
    if len(raw_setups) > 6:
        raise PlaybookValidationError("Playbook may define at most 6 setups to stay lean")

    seen_ids: set[str] = set()
    clean_setups: list[dict[str, Any]] = []
    enabled_count = 0

    for item in raw_setups:
        if not isinstance(item, dict):
            raise PlaybookValidationError("Each setup must be an object")
        sid = str(item.get("id") or "").strip().lower().replace(" ", "_")
        if not sid or sid in seen_ids:
            raise PlaybookValidationError(f"Setup id missing or duplicate: {sid!r}")
        seen_ids.add(sid)

        family = str(item.get("family") or "").strip()
        if family not in SUPPORTED_FAMILIES:
            raise PlaybookValidationError(
                f"Setup {sid!r} has unsupported family {family!r}; allowed: {sorted(SUPPORTED_FAMILIES)}"
            )

        direction = str(item.get("direction") or "both").strip().lower()
        if direction not in VALID_DIRECTIONS:
            raise PlaybookValidationError(f"Setup {sid!r} invalid direction {direction!r}")

        order_type = str(item.get("order_type") or "Market").strip()
        if order_type not in VALID_ORDER_TYPES:
            order_type = "Market"

        enabled = bool(item.get("enabled", True))
        if enabled:
            enabled_count += 1

        allowed_sessions = [
            str(s) for s in (item.get("allowed_sessions") or list(VALID_SESSIONS)) if str(s) in VALID_SESSIONS
        ]
        if not allowed_sessions:
            allowed_sessions = sorted(VALID_SESSIONS)

        qty = max(1, min(r.max_contracts, int(item.get("qty", global_rules["default_qty"]))))
        atr_stop_mult = round(max(0.35, min(3.0, float(item.get("atr_stop_mult", 1.1)))), 2)
        atr_target_mult = round(
            max(atr_stop_mult * 1.5, min(6.0, float(item.get("atr_target_mult", 2.2)))), 2
        )
        min_atr_5m = round(max(2.0, min(80.0, float(item.get("min_atr_5m", 6.0)))), 2)
        max_atr_5m = round(max(min_atr_5m + 2.0, min(180.0, float(item.get("max_atr_5m", 130.0)))), 2)

        params = item.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        clean_setups.append(
            {
                "id": sid,
                "name": str(item.get("name") or sid).strip(),
                "family": family,
                "enabled": enabled,
                "direction": direction,
                "order_type": order_type,
                "qty": qty,
                "atr_stop_mult": atr_stop_mult,
                "atr_target_mult": atr_target_mult,
                "min_atr_5m": min_atr_5m,
                "max_atr_5m": max_atr_5m,
                "min_vol_ratio": round(max(0.4, min(4.0, float(item.get("min_vol_ratio", 0.9)))), 2),
                "allowed_sessions": sorted(set(allowed_sessions)),
                "hypothesis": str(item.get("hypothesis") or "").strip() or f"{family} intraday setup",
                "params": {
                    "ema_fast": max(3, min(30, int(params.get("ema_fast", 9)))),
                    "ema_slow": max(10, min(80, int(params.get("ema_slow", 21)))),
                    "pullback_atr_mult": round(max(0.15, min(1.5, float(params.get("pullback_atr_mult", 0.45)))), 2),
                    "orb_minutes": max(5, min(45, int(params.get("orb_minutes", 15)))),
                    "lookback_bars": max(6, min(40, int(params.get("lookback_bars", 14)))),
                    "vwap_ext_atr": round(max(1.0, min(4.5, float(params.get("vwap_ext_atr", 1.8)))), 2),
                    "min_delta_ratio": round(max(-0.5, min(0.8, float(params.get("min_delta_ratio", 0.05)))), 2),
                },
            }
        )

    if enabled_count == 0:
        raise PlaybookValidationError("At least one setup in `setups` must remain enabled")

    return {
        "version": version,
        "parent_version": raw.get("parent_version"),
        "created_at": str(raw.get("created_at") or dbmod.utc_now_iso()),
        "authored_by": str(raw.get("authored_by") or "gemini"),
        "summary": summary,
        "changelog": changelog,
        "global_rules": global_rules,
        "setups": clean_setups,
    }


def load_active_playbook(config: Config) -> dict[str, Any]:
    if not config.playbook_path.is_file():
        raise FileNotFoundError(
            f"Active strategy playbook not found at {config.playbook_path}. "
            "Run `python3 -m mnq_agent.cli bootstrap-v1` first."
        )
    raw = json.loads(config.playbook_path.read_text(encoding="utf-8"))
    return validate_and_clamp_playbook(raw, rails=config.rails)


def save_new_playbook_version(
    config: Config,
    con: sqlite3.Connection,
    raw_playbook: dict[str, Any],
    *,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Validate, archive prior version in `playbook_history/`, save active JSON, and log to DB."""
    config.ensure_dirs()
    current: dict[str, Any] | None = None
    if config.playbook_path.is_file():
        try:
            current = load_active_playbook(config)
        except Exception:
            current = None

    candidate = dict(raw_playbook)
    if expected_version is not None:
        candidate["version"] = expected_version
    elif current is not None:
        candidate["version"] = int(current["version"]) + 1
        candidate["parent_version"] = int(current["version"])
    else:
        candidate["version"] = int(candidate.get("version") or 1)
        candidate["parent_version"] = None

    clean = validate_and_clamp_playbook(candidate, rails=config.rails)
    ver = int(clean["version"])

    # Archive previous active playbook if not already archived
    if current is not None:
        prev_ver = int(current["version"])
        prev_archive = config.playbook_history_dir / f"v{prev_ver}.json"
        if not prev_archive.exists():
            prev_archive.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")

    # Archive new version and write active strategy_playbook.json atomically
    ver_archive = config.playbook_history_dir / f"v{ver}.json"
    formatted = json.dumps(clean, indent=2) + "\n"
    ver_archive.write_text(formatted, encoding="utf-8")
    tmp = config.playbook_path.with_suffix(".json.tmp")
    tmp.write_text(formatted, encoding="utf-8")
    tmp.replace(config.playbook_path)

    dbmod.record_playbook_version(
        con,
        version=ver,
        parent_version=clean.get("parent_version"),
        summary=clean["summary"],
        changelog=clean["changelog"],
        playbook=clean,
        make_active=True,
    )
    dbmod.log_event(
        con,
        "playbook_updated",
        f"Activated strategy playbook v{ver}: {clean['changelog'][:180]}",
        details={"version": ver, "parent_version": clean.get("parent_version")},
    )
    return clean


def rollback_playbook(config: Config, con: sqlite3.Connection, target_version: int) -> dict[str, Any]:
    """Restore an archived playbook version from `playbook_history/v{n}.json` or SQLite."""
    archive = config.playbook_history_dir / f"v{target_version}.json"
    if archive.is_file():
        raw = json.loads(archive.read_text(encoding="utf-8"))
    else:
        row = con.execute(
            "SELECT playbook_json FROM playbook_versions WHERE version = ?",
            (target_version,),
        ).fetchone()
        if not row:
            raise FileNotFoundError(f"Playbook version v{target_version} not found in archive or DB")
        raw = json.loads(str(row["playbook_json"]))

    clean = validate_and_clamp_playbook(raw, rails=config.rails)
    tmp = config.playbook_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean, indent=2) + "\n", encoding="utf-8")
    tmp.replace(config.playbook_path)

    con.execute("UPDATE playbook_versions SET active = 0")
    con.execute("UPDATE playbook_versions SET active = 1 WHERE version = ?", (target_version,))
    dbmod.set_state(con, "active_playbook_version", target_version)
    dbmod.log_event(
        con,
        "playbook_rollback",
        f"Rolled back active strategy playbook to v{target_version}.",
        severity="warning",
        details={"version": target_version},
    )
    return clean
