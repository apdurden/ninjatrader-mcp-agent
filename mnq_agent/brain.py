"""Gemini structured intelligence layer via the `google-genai` Interactions API.

Invoked ONLY where AI adds genuine edge:
  1. Morning macro/RSS/calendar brief (once daily pre-market)
  2. Fuzzy entry/context confirmation when a deterministic playbook trigger fires
  3. Plain-English post-trade lesson after a trade closes
  4. Playbook bootstrap (`v1`) and structured EOD / N-trade Playbook Evolution (`v1 -> v2 -> v3`)
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Protocol

from .config import Config
from .playbook import SUPPORTED_FAMILIES, VALID_SESSIONS


class BrainError(RuntimeError):
    """Raised when structured Gemini inference fails after retry or lacks configuration."""


class BrainProtocol(Protocol):
    def generate_morning_brief(self, packet: dict[str, Any]) -> dict[str, Any]: ...
    def evaluate_entry_setup(self, packet: dict[str, Any]) -> dict[str, Any]: ...
    def generate_trade_lesson(self, packet: dict[str, Any]) -> dict[str, Any]: ...
    def bootstrap_playbook_v1(self, packet: dict[str, Any]) -> dict[str, Any]: ...
    def review_and_evolve_playbook(self, packet: dict[str, Any]) -> dict[str, Any]: ...


MORNING_BRIEF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["macro_bias", "volatility_regime", "summary_plain", "key_risks"],
    "properties": {
        "macro_bias": {"type": "string", "enum": ["bullish", "bearish", "neutral", "cautious"]},
        "volatility_regime": {"type": "string", "enum": ["low", "normal", "elevated", "event_driven"]},
        "summary_plain": {"type": "string", "minLength": 10, "maxLength": 700},
        "key_risks": {
            "type": "array",
            "items": {"type": "string", "maxLength": 160},
            "maxItems": 5,
        },
    },
}

ENTRY_GATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "decision",
        "qty",
        "entry_price",
        "stop_price",
        "target_price",
        "confidence",
        "thesis",
        "counterthesis",
    ],
    "properties": {
        "decision": {"type": "string", "enum": ["enter_market", "enter_limit", "pass"]},
        "qty": {"type": ["integer", "null"], "minimum": 1, "maximum": 2},
        "entry_price": {"type": ["number", "null"]},
        "stop_price": {"type": ["number", "null"]},
        "target_price": {"type": ["number", "null"]},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "thesis": {"type": "string", "minLength": 10, "maxLength": 700},
        "counterthesis": {"type": "string", "minLength": 10, "maxLength": 500},
    },
}

TRADE_LESSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["lesson_plain", "execution_grade"],
    "properties": {
        "lesson_plain": {"type": "string", "minLength": 15, "maxLength": 420},
        "execution_grade": {"type": "string", "enum": ["A", "B", "C", "D"]},
    },
}

_SETUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "id", "name", "family", "enabled", "direction", "order_type", "qty",
        "atr_stop_mult", "atr_target_mult", "min_atr_5m", "max_atr_5m",
        "min_vol_ratio", "allowed_sessions", "hypothesis", "params",
    ],
    "properties": {
        "id": {"type": "string"},
        "name": {"type": "string"},
        "family": {"type": "string", "enum": sorted(SUPPORTED_FAMILIES)},
        "enabled": {"type": "boolean"},
        "direction": {"type": "string", "enum": ["long", "short", "both"]},
        "order_type": {"type": "string", "enum": ["Market", "Limit"]},
        "qty": {"type": "integer"},
        "atr_stop_mult": {"type": "number"},
        "atr_target_mult": {"type": "number"},
        "min_atr_5m": {"type": "number"},
        "max_atr_5m": {"type": "number"},
        "min_vol_ratio": {"type": "number"},
        "allowed_sessions": {
            "type": "array",
            "items": {"type": "string", "enum": sorted(VALID_SESSIONS)},
        },
        "hypothesis": {"type": "string"},
        "params": {
            "type": "object",
            "required": [
                "ema_fast", "ema_slow", "pullback_atr_mult", "orb_minutes",
                "lookback_bars", "vwap_ext_atr", "min_delta_ratio",
            ],
            "properties": {
                "ema_fast": {"type": "integer"},
                "ema_slow": {"type": "integer"},
                "pullback_atr_mult": {"type": "number"},
                "orb_minutes": {"type": "integer"},
                "lookback_bars": {"type": "integer"},
                "vwap_ext_atr": {"type": "number"},
                "min_delta_ratio": {"type": "number"},
            },
        },
    },
}

_PLAYBOOK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summary", "changelog", "global_rules", "setups"],
    "properties": {
        "summary": {"type": "string"},
        "changelog": {"type": "string"},
        "global_rules": {
            "type": "object",
            "required": [
                "opening_range_wait_minutes", "avoid_session_buckets",
                "max_trades_per_day", "cooldown_minutes_after_loss",
                "cooldown_minutes_after_win", "min_net_rr", "default_qty",
                "max_spread_ticks",
            ],
            "properties": {
                "opening_range_wait_minutes": {"type": "integer"},
                "avoid_session_buckets": {
                    "type": "array",
                    "items": {"type": "string", "enum": sorted(VALID_SESSIONS)},
                },
                "max_trades_per_day": {"type": "integer"},
                "cooldown_minutes_after_loss": {"type": "integer"},
                "cooldown_minutes_after_win": {"type": "integer"},
                "min_net_rr": {"type": "number"},
                "default_qty": {"type": "integer"},
                "max_spread_ticks": {"type": "integer"},
            },
        },
        "setups": {
            "type": "array",
            "items": _SETUP_SCHEMA,
        },
    },
}

EVOLUTION_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["eod_summary_plain", "should_evolve", "evolution_reason", "next_playbook"],
    "properties": {
        "eod_summary_plain": {"type": "string"},
        "should_evolve": {"type": "boolean"},
        "evolution_reason": {"type": "string"},
        "next_playbook": {
            "anyOf": [
                _PLAYBOOK_SCHEMA,
                {"type": "null"},
            ]
        },
    },
}


def parse_structured_json(
    raw: str,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Parse a JSON object from Gemini output (direct or fenced) and enforce required keys."""
    if not isinstance(raw, str):
        raise BrainError("Expected text response from Gemini")
    text = raw.strip()
    if not text:
        raise BrainError("Empty structured response from Gemini")

    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        if "{" in text and "}" in text:
            candidate = text[text.find("{") : text.rfind("}") + 1]
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError as inner_exc:
                raise BrainError(f"Malformed JSON from Gemini: {text[:300]}") from inner_exc
        else:
            raise BrainError(f"Malformed JSON from Gemini: {text[:300]}") from exc

    if not isinstance(parsed, dict):
        raise BrainError(f"Expected JSON object from Gemini, got {type(parsed).__name__}")

    missing = [k for k in required_keys if k not in parsed]
    if missing:
        raise BrainError(f"Missing required keys in Gemini JSON response: {missing}")
    return parsed


class GeminiInteractionsBrain:
    """Invokes Gemini through the `google-genai` Interactions API with strict JSON schemas."""

    def __init__(self, config: Config, client: Any | None = None) -> None:
        self.config = config
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        api_key = (self.config.gemini_api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise BrainError("GEMINI_API_KEY is not set")
        from google import genai

        self._client = genai.Client(api_key=api_key)
        return self._client

    def _call(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        model: str,
        required_keys: tuple[str, ...],
        timeout_seconds: int | None = None,
    ) -> tuple[dict[str, Any], int]:
        del timeout_seconds  # Reserved for caller compatibility
        client = self._get_client()
        last_err: Exception | None = None
        t0 = time.perf_counter()
        for _attempt in range(2):
            try:
                interaction = client.interactions.create(
                    model=model,
                    input=prompt,
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema,
                    },
                    store=False,
                )
                raw = getattr(interaction, "output_text", None) or ""
                parsed = parse_structured_json(raw, required_keys=required_keys)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                return parsed, latency_ms
            except Exception as exc:
                last_err = exc
        raise BrainError(f"Gemini Interactions call failed after retry: {last_err}") from last_err

    def generate_morning_brief(self, packet: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "You are the macro strategist for an autonomous Micro E-mini Nasdaq-100 (MNQ) intraday Demo trader.\n"
            "Review today's US economic releases, RSS market headlines, and prior session stats.\n"
            "Write `summary_plain` in crisp, plain English for a human trader (2-3 sentences max, NO snake_case variable names): "
            "lead with the single biggest market driver or holiday/liquidity note for MNQ today, then mention key scheduled release times.\n"
            "Do NOT call any tools or modify files. Return ONLY the required JSON.\n\n"
            f"DATA:\n{json.dumps(packet, separators=(',', ':'))}"
        )
        res, _ = self._call(
            prompt,
            MORNING_BRIEF_SCHEMA,
            model=self.config.analyst_model,
            required_keys=("macro_bias", "volatility_regime", "summary_plain"),
        )
        return res

    def evaluate_entry_setup(self, packet: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "You are the disciplined intraday MNQ (Micro E-mini Nasdaq-100, $2/pt, 0.25 tick) execution filter.\n"
            "A deterministic trigger from your active strategy playbook just fired. Decide whether to take the trade "
            "(`enter_market` or `enter_limit`) or `pass`.\n"
            "Hard rules enforced downstream by Python:\n"
            "- Max 2 contracts total; keep worst-case risk (stop distance * $2 * qty + $2.80/contract fees & slippage) <= $95 "
            "(strictly below the $100 per-trade cap and well inside the -$250 daily loss limit).\n"
            "- Minimum net reward-to-risk >= 1.5x (or playbook min_net_rr) AFTER $1.80/contract RT fees and 2 ticks slippage.\n"
            "- Every entry MUST specify exact `entry_price`, `stop_price`, and `target_price` snapped to 0.25 ticks.\n"
            "- Respect `morning_brief`, `historical_feedback` (win rate/avg R by setup/session/direction), and `recent_lessons`.\n"
            "- Write `thesis` and `counterthesis` in clear, plain English for a human trader (NO raw snake_case variable names "
            "like `vwap_dist_pts` or `vol_delta_ratio`; lead with ONE clear plain-English sentence explaining the edge).\n"
            "- Do NOT call any broker/shell/web tools. Return ONLY the required JSON.\n\n"
            f"DATA:\n{json.dumps(packet, separators=(',', ':'))}"
        )
        res, latency_ms = self._call(
            prompt,
            ENTRY_GATE_SCHEMA,
            model=self.config.analyst_model,
            required_keys=("decision", "thesis", "counterthesis"),
        )
        res["_latency_ms"] = latency_ms
        return res

    def generate_trade_lesson(self, packet: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "You are reviewing a completed Micro E-mini Nasdaq-100 (MNQ) intraday Demo trade.\n"
            "Write a concise 1-2 sentence plain-English takeaway (`lesson_plain`) focusing on what actually worked or failed "
            "(entry timing, stop placement vs MAE, target ambition vs MFE, session character, or orderflow).\n"
            "CRITICAL: Write directly as a trader's journal note — NO prompt meta-commentary, NO snake_case field names, "
            "and NO jargon dumps. Do NOT call any tools. Return ONLY the required JSON.\n\n"
            f"TRADE:\n{json.dumps(packet, separators=(',', ':'))}"
        )
        res, _ = self._call(
            prompt,
            TRADE_LESSON_SCHEMA,
            model=self.config.reflection_model,
            required_keys=("lesson_plain", "execution_grade"),
        )
        return res

    def bootstrap_playbook_v1(self, packet: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "You are designing Version 1 (`v1`) of your own autonomous intraday trading playbook for Micro E-mini Nasdaq-100 "
            "(MNQ, CME, $2.00/pt, $0.50/tick, $1.80 round-trip fees per contract) on a $5,000 Demo account.\n"
            "Hard Python rails (you cannot weaken these): US RTH 9:30 AM - 4:00 PM ET only, hard flatten 3:55 PM ET, "
            "-$250 daily loss limit, max 2 contracts total, <= $90 stop risk per trade (so 1 loss stays well below $100).\n"
            "Inspect the live recent MNQ market statistics (recent 1m/5m/15m/Daily ATR, session ranges, volume, price level) below "
            "and design 3 clean, complementary, testable intraday hypotheses using our supported deterministic setup families:\n"
            f"  {sorted(SUPPORTED_FAMILIES)}\n"
            "Guidelines:\n"
            "- Calibrate `min_atr_5m`, `max_atr_5m`, `atr_stop_mult`, and `atr_target_mult` realistically to live MNQ ATR "
            "so a 1-contract stop fits comfortably inside $90 (45 points max on 1 MNQ; 22 points max on 2 MNQ) and clears >= 1.8x net R:R.\n"
            "- Start conservatively with `default_qty: 1` for v1 until Demo expectancy proves itself.\n"
            "- Write `summary`, `changelog`, and every setup `hypothesis` in clear, plain English (no snake_case jargon).\n"
            "- Do NOT call any tools or modify files. Return ONLY the required JSON.\n\n"
            f"LIVE MNQ MARKET PROFILE:\n{json.dumps(packet, separators=(',', ':'))}"
        )
        res, _ = self._call(
            prompt,
            _PLAYBOOK_SCHEMA,
            model=self.config.evolution_model,
            required_keys=("summary", "changelog", "global_rules", "setups"),
            timeout_seconds=self.config.evolution_timeout_seconds,
        )
        return res

    def review_and_evolve_playbook(self, packet: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "You are running the structured End-of-Day / Self-Improvement Evolution Review for our MNQ Demo trading agent.\n"
            "Analyze the active strategy playbook, today's trades, cumulative performance by version/setup/direction/session, "
            "MAE vs MFE excursions, and fee drag.\n"
            "Decision rule for `should_evolve`:\n"
            "- If fewer than 6 closed trades exist on the active playbook version AND there is no obvious structural flaw "
            "(like stops being way too tight for current ATR), keep `should_evolve: false` and `next_playbook: null` so we don't overfit noise.\n"
            "- When clear evidence exists (e.g., a setup or session bucket consistently loses money, MAE shows stops are too tight, "
            "MFE shows targets are too ambitious, or ATR regime shifted), set `should_evolve: true` and provide a concrete updated "
            "`next_playbook` (pruning or tightening weak setups, adjusting ATR multipliers/sessions, or testing a refined hypothesis) "
            "with a crisp plain-English `changelog`.\n"
            "- Write `eod_summary_plain`, `evolution_reason`, and any `changelog` in clear, plain English (no raw snake_case names).\n"
            "- Do NOT call any tools or edit files. Return ONLY the required JSON.\n\n"
            f"REVIEW DATA:\n{json.dumps(packet, separators=(',', ':'))}"
        )
        res, _ = self._call(
            prompt,
            EVOLUTION_REVIEW_SCHEMA,
            model=self.config.evolution_model,
            required_keys=("eod_summary_plain", "should_evolve", "evolution_reason"),
            timeout_seconds=self.config.evolution_timeout_seconds,
        )
        return res


class MockBrain:
    """Deterministic offline BrainProtocol implementation for testing and dry runs."""

    def generate_morning_brief(self, packet: dict[str, Any]) -> dict[str, Any]:
        date_str = str(packet.get("trade_date") or "today")
        return {
            "macro_bias": "neutral",
            "volatility_regime": "normal",
            "summary_plain": (
                f"Balanced pre-market tone for MNQ on {date_str}; awaiting clean RTH opening range confirmation."
            ),
            "key_risks": ["Scheduled US macro releases and opening-range liquidity sweeps."],
        }

    def evaluate_entry_setup(self, packet: dict[str, Any]) -> dict[str, Any]:
        symbol = str(packet.get("symbol") or "MNQ")
        return {
            "decision": "pass",
            "qty": None,
            "entry_price": None,
            "stop_price": None,
            "target_price": None,
            "confidence": "medium",
            "thesis": f"Offline mock mode passes on {symbol} setup to keep evaluation non-intrusive.",
            "counterthesis": "A strong directional trend continuation could move without a second pullback.",
            "_latency_ms": 0,
        }

    def generate_trade_lesson(self, packet: dict[str, Any]) -> dict[str, Any]:
        symbol = str(packet.get("symbol") or "MNQ")
        return {
            "lesson_plain": f"Review {symbol} execution against session VWAP and planned stop distance.",
            "execution_grade": "B",
        }

    def bootstrap_playbook_v1(self, packet: dict[str, Any]) -> dict[str, Any]:
        del packet
        return {
            "summary": "Conservative single-contract opening-range VWAP pullback playbook for MNQ Demo.",
            "changelog": "Initial offline mock playbook v1.",
            "global_rules": {
                "opening_range_wait_minutes": 15,
                "avoid_session_buckets": ["lunch_chop"],
                "max_trades_per_day": 3,
                "cooldown_minutes_after_loss": 20,
                "cooldown_minutes_after_win": 10,
                "min_net_rr": 1.8,
                "default_qty": 1,
                "max_spread_ticks": 4,
            },
            "setups": [
                {
                    "id": "opening_range_vwap_pullback",
                    "name": "Opening-Range VWAP Pullback",
                    "family": "vwap_pullback",
                    "enabled": True,
                    "direction": "both",
                    "order_type": "Market",
                    "qty": 1,
                    "atr_stop_mult": 1.0,
                    "atr_target_mult": 2.0,
                    "min_atr_5m": 6.0,
                    "max_atr_5m": 60.0,
                    "min_vol_ratio": 0.9,
                    "allowed_sessions": ["open_drive", "mid_morning"],
                    "hypothesis": "Pullbacks toward session VWAP after the initial opening range offer clean risk-defined entries.",
                    "params": {
                        "ema_fast": 9,
                        "ema_slow": 21,
                        "pullback_atr_mult": 0.45,
                        "orb_minutes": 15,
                        "lookback_bars": 14,
                        "vwap_ext_atr": 1.8,
                        "min_delta_ratio": 0.05,
                    },
                }
            ],
        }

    def review_and_evolve_playbook(self, packet: dict[str, Any]) -> dict[str, Any]:
        date_str = str(packet.get("trade_date") or "today")
        return {
            "eod_summary_plain": f"Session {date_str} completed under all hard safety rails.",
            "should_evolve": False,
            "evolution_reason": "Sample size too small to justify altering active parameters.",
            "next_playbook": None,
        }
