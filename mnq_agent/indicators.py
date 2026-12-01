"""Fast pure-Python indicators, orderflow delta, and deterministic setup scanner (<5ms)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from .calendar_guard import ET_TZ, session_bucket, to_et
from .config import HardSafetyRails
from .risk_engine import round_to_tick


def _bar_vol(bar: dict[str, Any]) -> float:
    if "volume" in bar and bar["volume"] is not None:
        return float(bar["volume"])
    return float(bar.get("upVolume") or 0.0) + float(bar.get("downVolume") or 0.0)


def _bar_delta(bar: dict[str, Any]) -> float:
    return float(bar.get("upVolume") or 0.0) - float(bar.get("downVolume") or 0.0)


def _bar_dt_et(bar: dict[str, Any]) -> datetime | None:
    raw = str(bar.get("timestamp") or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return to_et(datetime.fromisoformat(raw))
    except ValueError:
        return None


def trim_incomplete_bars(
    bars: list[dict[str, Any]],
    bar_minutes: int,
    now_et: datetime,
) -> list[dict[str, Any]]:
    """Drop trailing in-progress bars whose candle period has not yet closed."""
    if len(bars) <= 1:
        return bars
    trimmed = list(bars)
    dur = timedelta(minutes=bar_minutes)
    while len(trimmed) > 1:
        dt = _bar_dt_et(trimmed[-1])
        if dt is None:
            break
        # If the bar opened less than `bar_minutes` ago, it is still forming (partial volume/range)
        if dt + dur > now_et:
            trimmed.pop()
        else:
            break
    return trimmed


def ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (max(1, period) + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def atr_series(bars: list[dict[str, Any]], period: int = 14) -> list[float]:
    if not bars:
        return []
    trs: list[float] = []
    prev_close: float | None = None
    for b in bars:
        hi = float(b["high"])
        lo = float(b["low"])
        cl = float(b["close"])
        if prev_close is None:
            tr = hi - lo
        else:
            tr = max(hi - lo, abs(hi - prev_close), abs(lo - prev_close))
        trs.append(tr)
        prev_close = cl
    if len(trs) <= period:
        avg = sum(trs) / max(1, len(trs))
        return [avg for _ in trs]
    out: list[float] = []
    cur = sum(trs[:period]) / period
    out.extend([cur] * period)
    for tr in trs[period:]:
        cur = (cur * (period - 1) + tr) / period
        out.append(cur)
    return out


def rsi_series(closes: list[float], period: int = 14) -> list[float]:
    if len(closes) < 2:
        return [50.0] * len(closes)
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(0.0, diff))
        losses.append(max(0.0, -diff))
    out = [50.0]
    avg_g = sum(gains[:period]) / max(1, min(period, len(gains)))
    avg_l = sum(losses[:period]) / max(1, min(period, len(losses)))
    for idx in range(len(gains)):
        if idx >= period:
            avg_g = (avg_g * (period - 1) + gains[idx]) / period
            avg_l = (avg_l * (period - 1) + losses[idx]) / period
        if avg_l == 0:
            out.append(100.0 if avg_g > 0 else 50.0)
        else:
            rs = avg_g / avg_l
            out.append(100.0 - (100.0 / (1.0 + rs)))
    return out


def compute_rth_vwap(bars: list[dict[str, Any]], now_et: datetime) -> tuple[float | None, float]:
    """Compute session VWAP (anchored at today's 9:30 AM ET RTH open) and price std-dev."""
    rth_open = datetime(now_et.year, now_et.month, now_et.day, 9, 30, tzinfo=ET_TZ)
    rth_bars = []
    for b in bars:
        dt = _bar_dt_et(b)
        if dt is not None and dt >= rth_open:
            rth_bars.append(b)
    if not rth_bars:
        # Fallback to last 24 bars if called outside RTH (e.g. diagnostics / pre-market)
        rth_bars = bars[-24:]
    if not rth_bars:
        return None, 0.0

    cum_pv = 0.0
    cum_v = 0.0
    typical_prices: list[tuple[float, float]] = []
    for b in rth_bars:
        tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3.0
        vol = max(1.0, _bar_vol(b))
        cum_pv += tp * vol
        cum_v += vol
        typical_prices.append((tp, vol))
    if cum_v <= 0:
        return None, 0.0
    vwap = cum_pv / cum_v
    var = sum(vol * ((tp - vwap) ** 2) for tp, vol in typical_prices) / cum_v
    return vwap, math.sqrt(max(0.0, var))


def compute_opening_range(
    bars_1m: list[dict[str, Any]],
    now_et: datetime,
    orb_minutes: int = 15,
) -> tuple[float | None, float | None, bool]:
    """Return (or_high, or_low, orb_complete) for today's RTH opening range."""
    rth_open = datetime(now_et.year, now_et.month, now_et.day, 9, 30, tzinfo=ET_TZ)
    rth_or_end = rth_open + timedelta(minutes=orb_minutes)
    or_bars = []
    for b in bars_1m:
        dt = _bar_dt_et(b)
        if dt is not None and rth_open <= dt < rth_or_end:
            or_bars.append(b)
    if not or_bars:
        return None, None, False
    hi = max(float(b["high"]) for b in or_bars)
    lo = min(float(b["low"]) for b in or_bars)
    complete = now_et >= rth_or_end and len(or_bars) >= max(3, orb_minutes // 2)
    return hi, lo, complete


def compute_market_features(
    bars_1m: list[dict[str, Any]],
    bars_5m: list[dict[str, Any]],
    bars_15m: list[dict[str, Any]],
    quote: dict[str, Any],
    now_et: datetime,
) -> dict[str, Any]:
    """Compute compact, ML-ready numeric features from completed MNQ bars + live top-of-book."""
    b1 = trim_incomplete_bars(bars_1m, 1, now_et)
    b5 = trim_incomplete_bars(bars_5m, 5, now_et)
    b15 = trim_incomplete_bars(bars_15m, 15, now_et)

    last = float(quote.get("lastPrice") or (b1[-1]["close"] if b1 else 0.0))
    bid = float(quote.get("bidPrice") or last)
    ask = float(quote.get("askPrice") or last)
    spread_pts = max(0.0, round(ask - bid, 4))

    c5 = [float(b["close"]) for b in b5]
    c15 = [float(b["close"]) for b in b15]
    ema9_5m = ema_series(c5, 9)
    ema21_5m = ema_series(c5, 21)
    ema9_15m = ema_series(c15, 9)
    ema21_15m = ema_series(c15, 21)
    atr5 = atr_series(b5, 14)
    atr1 = atr_series(b1, 14)
    rsi5 = rsi_series(c5, 14)

    cur_atr5 = round(atr5[-1], 3) if atr5 else 0.0
    cur_atr1 = round(atr1[-1], 3) if atr1 else 0.0
    cur_ema9_5m = ema9_5m[-1] if ema9_5m else last
    cur_ema21_5m = ema21_5m[-1] if ema21_5m else last
    cur_ema9_15m = ema9_15m[-1] if ema9_15m else last
    cur_ema21_15m = ema21_15m[-1] if ema21_15m else last

    # EMA slope normalized by ATR over last 3 5m bars
    if len(ema9_5m) >= 4 and cur_atr5 > 0:
        ema_slope = round((ema9_5m[-1] - ema9_5m[-4]) / cur_atr5, 3)
    else:
        ema_slope = 0.0

    vwap, vwap_std = compute_rth_vwap(b1 or b5, now_et)
    vwap_val = round(vwap, 2) if vwap is not None else last
    vwap_dist_pts = round(last - vwap_val, 2)

    # Recent completed 5m volume ratio (vs trailing 12-bar mean so afternoon isn't penalized by 9:30 open spike)
    vols_5m = [_bar_vol(b) for b in b5]
    avg_vol_5m = sum(vols_5m[-13:-1]) / max(1, len(vols_5m[-13:-1])) if len(vols_5m) > 2 else (vols_5m[-1] if vols_5m else 1.0)
    cur_vol_5m = vols_5m[-1] if vols_5m else 0.0
    vol_ratio_5m = round(cur_vol_5m / max(1.0, avg_vol_5m), 2)

    # Trigger-bar orderflow delta ratio (completed 5m candle; responsive to real MNQ imbalances)
    cur_delta = _bar_delta(b5[-1]) if b5 else 0.0
    vol_delta_ratio = round(cur_delta / max(1.0, cur_vol_5m), 3)

    trend_5m = "up" if cur_ema9_5m > cur_ema21_5m and ema_slope > 0.1 else (
        "down" if cur_ema9_5m < cur_ema21_5m and ema_slope < -0.1 else "flat"
    )
    trend_15m = "up" if cur_ema9_15m > cur_ema21_15m else (
        "down" if cur_ema9_15m < cur_ema21_15m else "flat"
    )

    # Classify intraday volatility regime
    if cur_atr5 >= 28.0:
        vol_regime = "high_volatility"
    elif cur_atr5 <= 8.0:
        vol_regime = "low_volatility"
    elif trend_5m == trend_15m and trend_5m != "flat" and abs(ema_slope) >= 0.35:
        vol_regime = f"trending_{trend_5m}"
    else:
        vol_regime = "balanced_chop"

    return {
        "last_price": round(last, 2),
        "bid_price": round(bid, 2),
        "ask_price": round(ask, 2),
        "spread_pts": spread_pts,
        "spread_ticks": round(spread_pts / 0.25, 2),
        "session_bucket": session_bucket(now_et),
        "atr_1m": cur_atr1,
        "atr_5m": cur_atr5,
        "rsi_5m": round(rsi5[-1], 1) if rsi5 else 50.0,
        "ema9_5m": round(cur_ema9_5m, 2),
        "ema21_5m": round(cur_ema21_5m, 2),
        "ema9_15m": round(cur_ema9_15m, 2),
        "ema21_15m": round(cur_ema21_15m, 2),
        "ema_slope": ema_slope,
        "trend_5m": trend_5m,
        "trend_15m": trend_15m,
        "vwap": vwap_val,
        "vwap_std": round(vwap_std, 2),
        "vwap_dist_pts": vwap_dist_pts,
        "vol_ratio_5m": vol_ratio_5m,
        "vol_delta_ratio": vol_delta_ratio,
        "volatility_regime": vol_regime,
    }


@dataclass(frozen=True)
class SetupCandidate:
    setup_id: str
    setup_name: str
    family: str
    direction: str  # "Long" | "Short"
    order_type: str  # "Market" | "Limit"
    qty: int
    suggested_entry: float
    suggested_stop: float
    suggested_target: float
    trigger_summary: str
    score: float
    features: dict[str, Any]


def _build_bracket_levels(
    direction: str,
    entry: float,
    atr_5m: float,
    stop_mult: float,
    target_mult: float,
    qty: int,
    rails: HardSafetyRails,
) -> tuple[float, float, float]:
    """Compute tick-aligned entry/stop/target respecting hard per-trade risk caps."""
    raw_stop_pts = max(rails.min_stop_points, atr_5m * stop_mult)
    # Clamp stop distance so suggested bracket starts within the hard per-trade cap
    max_stop_pts_for_qty = (rails.max_trade_stop_usd / (rails.point_value * max(1, qty))) - 0.5
    stop_pts = round_to_tick(min(raw_stop_pts, max(rails.min_stop_points, max_stop_pts_for_qty)), rails.tick_size)
    # Keep target proportional to the actual (possibly clamped) stop so R:R stays realistic (~2.0-2.5R)
    rr_ratio = max(1.9, min(3.0, target_mult / max(0.1, stop_mult)))
    target_pts = round_to_tick(min(atr_5m * target_mult, stop_pts * rr_ratio), rails.tick_size)
    target_pts = max(round_to_tick(stop_pts * 1.9, rails.tick_size), target_pts)

    entry_t = round_to_tick(entry, rails.tick_size)
    if direction == "Long":
        return entry_t, round_to_tick(entry_t - stop_pts, rails.tick_size), round_to_tick(entry_t + target_pts, rails.tick_size)
    return entry_t, round_to_tick(entry_t + stop_pts, rails.tick_size), round_to_tick(entry_t - target_pts, rails.tick_size)


def scan_playbook_setups(
    playbook: dict[str, Any],
    bars_1m: list[dict[str, Any]],
    bars_5m: list[dict[str, Any]],
    bars_15m: list[dict[str, Any]],
    quote: dict[str, Any],
    now_et: datetime,
    *,
    rails: HardSafetyRails | None = None,
) -> tuple[dict[str, Any], list[SetupCandidate]]:
    """Deterministically evaluate every enabled setup in `strategy_playbook.json` on completed candles."""
    r = rails or HardSafetyRails()
    b1 = trim_incomplete_bars(bars_1m, 1, now_et)
    b5 = trim_incomplete_bars(bars_5m, 5, now_et)
    b15 = trim_incomplete_bars(bars_15m, 15, now_et)
    features = compute_market_features(b1, b5, b15, quote, now_et)
    if len(b5) < 22 or len(b1) < 15:
        return features, []

    g = playbook.get("global_rules") or {}
    bucket = features["session_bucket"]
    if bucket in (g.get("avoid_session_buckets") or []):
        return features, []

    # Respect playbook opening range wait minutes after 9:30 AM ET
    wait_min = int(g.get("opening_range_wait_minutes") or 0)
    rth_open = datetime(now_et.year, now_et.month, now_et.day, 9, 30, tzinfo=ET_TZ)
    if now_et < rth_open + timedelta(minutes=wait_min):
        return features, []

    # Spread sanity gate
    max_spread_ticks = int(g.get("max_spread_ticks") or 4)
    if features["spread_ticks"] > max_spread_ticks:
        return features, []

    candidates: list[SetupCandidate] = []
    last_5m = b5[-1]
    prev_5m = b5[-2]
    last_1m = b1[-1]
    atr5 = features["atr_5m"]
    vwap = features["vwap"]
    bid = features["bid_price"]
    ask = features["ask_price"]
    c5 = [float(b["close"]) for b in b5]

    for setup in playbook.get("setups") or []:
        if not setup.get("enabled", True):
            continue
        if bucket not in (setup.get("allowed_sessions") or []):
            continue
        if atr5 < float(setup["min_atr_5m"]) or atr5 > float(setup["max_atr_5m"]):
            continue
        if features["vol_ratio_5m"] < float(setup["min_vol_ratio"]):
            continue

        family = setup["family"]
        allowed_dir = setup["direction"]
        p = setup.get("params") or {}
        ema_f = ema_series(c5, int(p.get("ema_fast", 9)))
        ema_s = ema_series(c5, int(p.get("ema_slow", 21)))
        pb_band = atr5 * float(p.get("pullback_atr_mult", 0.45))
        min_delta = float(p.get("min_delta_ratio", 0.05))
        qty = int(setup["qty"])
        order_type = str(setup["order_type"])

        matched_dir: str | None = None
        summary = ""
        score = 0.0

        # 1. VWAP Pullback in Direction of Trend
        if family == "vwap_pullback":
            bull_trend = ema_f[-1] > ema_s[-1] and features["trend_15m"] != "down"
            bear_trend = ema_f[-1] < ema_s[-1] and features["trend_15m"] != "up"
            bar_cl = float(last_5m["close"])
            close_cap = max(pb_band * 1.35, atr5 * 0.65)
            near_vwap_bull = (
                float(last_5m["low"]) <= vwap + pb_band
                and bar_cl >= vwap
                and (bar_cl - vwap) <= close_cap
                and (features["last_price"] - vwap) <= close_cap
                and bar_cl > float(last_5m["open"])
            )
            near_vwap_bear = (
                float(last_5m["high"]) >= vwap - pb_band
                and bar_cl <= vwap
                and (vwap - bar_cl) <= close_cap
                and (vwap - features["last_price"]) <= close_cap
                and bar_cl < float(last_5m["open"])
            )
            if allowed_dir in ("long", "both") and bull_trend and near_vwap_bull and features["vol_delta_ratio"] >= min_delta:
                matched_dir = "Long"
                summary = f"5m pullback held session VWAP ({vwap:.2f}) in uptrend with positive buying delta ({features['vol_delta_ratio']:+.2f})."
                score = 1.0 + features["vol_delta_ratio"] + min(1.0, features["vol_ratio_5m"] * 0.3)
            elif allowed_dir in ("short", "both") and bear_trend and near_vwap_bear and features["vol_delta_ratio"] <= -min_delta:
                matched_dir = "Short"
                summary = f"5m rally rejected session VWAP ({vwap:.2f}) in downtrend with negative selling delta ({features['vol_delta_ratio']:+.2f})."
                score = 1.0 + abs(features["vol_delta_ratio"]) + min(1.0, features["vol_ratio_5m"] * 0.3)

        # 2. Opening Range Breakout (ORB)
        elif family == "opening_range_breakout":
            orb_min = int(p.get("orb_minutes", 15))
            or_hi, or_lo, orb_ready = compute_opening_range(b1, now_et, orb_minutes=orb_min)
            if orb_ready and or_hi is not None and or_lo is not None:
                c_now = float(last_1m["close"])
                c_prev = float(b1[-2]["close"])
                # Fresh breakout within 1.0 ATR of the OR boundary (never chase far extensions)
                if (
                    allowed_dir in ("long", "both")
                    and c_now > or_hi
                    and (c_prev <= or_hi or float(last_1m["low"]) <= or_hi + 0.35 * atr5)
                    and (c_now - or_hi) <= atr5
                    and c_now > vwap
                    and features["vol_delta_ratio"] >= min_delta
                ):
                    matched_dir = "Long"
                    summary = f"Broke above {orb_min}m opening range high ({or_hi:.2f}) above VWAP with volume ratio {features['vol_ratio_5m']:.2f}x."
                    score = 1.1 + features["vol_delta_ratio"]
                elif (
                    allowed_dir in ("short", "both")
                    and c_now < or_lo
                    and (c_prev >= or_lo or float(last_1m["high"]) >= or_lo - 0.35 * atr5)
                    and (or_lo - c_now) <= atr5
                    and c_now < vwap
                    and features["vol_delta_ratio"] <= -min_delta
                ):
                    matched_dir = "Short"
                    summary = f"Broke below {orb_min}m opening range low ({or_lo:.2f}) below VWAP with volume ratio {features['vol_ratio_5m']:.2f}x."
                    score = 1.1 + abs(features["vol_delta_ratio"])

        # 3. EMA Trend Continuation
        elif family == "ema_trend_continuation":
            ef = ema_f[-1]
            es = ema_s[-1]
            bull_pullback = (
                ef > es
                and features["trend_15m"] == "up"
                and float(last_5m["close"]) > vwap
                and float(last_5m["low"]) <= ef + pb_band * 0.6
                and float(last_5m["close"]) > ef
                and float(last_5m["close"]) > float(prev_5m["close"])
                and 42.0 <= features["rsi_5m"] <= 68.0
            )
            bear_pullback = (
                ef < es
                and features["trend_15m"] == "down"
                and float(last_5m["close"]) < vwap
                and float(last_5m["high"]) >= ef - pb_band * 0.6
                and float(last_5m["close"]) < ef
                and float(last_5m["close"]) < float(prev_5m["close"])
                and 32.0 <= features["rsi_5m"] <= 58.0
            )
            if allowed_dir in ("long", "both") and bull_pullback and features["vol_delta_ratio"] >= min_delta:
                matched_dir = "Long"
                summary = f"5m & 15m uptrend pullback held fast EMA ({ef:.2f}) above VWAP with RSI {features['rsi_5m']:.1f}."
                score = 1.0 + abs(features["ema_slope"]) * 0.5
            elif allowed_dir in ("short", "both") and bear_pullback and features["vol_delta_ratio"] <= -min_delta:
                matched_dir = "Short"
                summary = f"5m & 15m downtrend rally rejected fast EMA ({ef:.2f}) below VWAP with RSI {features['rsi_5m']:.1f}."
                score = 1.0 + abs(features["ema_slope"]) * 0.5

        # 4. Liquidity Sweep Reversal (stop-run fakeout back into range)
        elif family == "liquidity_sweep_reversal":
            lb = int(p.get("lookback_bars", 14))
            window = b5[-(lb + 1):-1]
            if len(window) >= 6:
                swing_hi = max(float(b["high"]) for b in window)
                swing_lo = min(float(b["low"]) for b in window)
                bar_hi = float(last_5m["high"])
                bar_lo = float(last_5m["low"])
                bar_cl = float(last_5m["close"])
                bar_op = float(last_5m["open"])
                lower_wick = min(bar_op, bar_cl) - bar_lo
                upper_wick = bar_hi - max(bar_op, bar_cl)
                bar_rng = max(0.25, bar_hi - bar_lo)
                if (
                    allowed_dir in ("long", "both")
                    and bar_lo < swing_lo
                    and bar_cl > swing_lo
                    and bar_cl > bar_op
                    and (lower_wick / bar_rng) >= 0.35
                    and features["vol_delta_ratio"] >= 0.0
                ):
                    matched_dir = "Long"
                    summary = f"Swept below {lb}-bar swing low ({swing_lo:.2f}) and closed green back inside with a strong rejection wick."
                    score = 1.05 + (lower_wick / bar_rng)
                elif (
                    allowed_dir in ("short", "both")
                    and bar_hi > swing_hi
                    and bar_cl < swing_hi
                    and bar_cl < bar_op
                    and (upper_wick / bar_rng) >= 0.35
                    and features["vol_delta_ratio"] <= 0.0
                ):
                    matched_dir = "Short"
                    summary = f"Swept above {lb}-bar swing high ({swing_hi:.2f}) and closed red back inside with a strong rejection wick."
                    score = 1.05 + (upper_wick / bar_rng)

        # 5. VWAP Mean Reversion (stretched extension snapping back)
        elif family == "vwap_mean_reversion":
            ext_pts = atr5 * float(p.get("vwap_ext_atr", 1.8))
            bar_cl = float(last_5m["close"])
            bar_op = float(last_5m["open"])
            if (
                allowed_dir in ("long", "both")
                and (vwap - bar_cl) >= ext_pts
                and bar_cl > bar_op
                and features["rsi_5m"] <= 34.0
            ):
                matched_dir = "Long"
                summary = f"Price stretched {vwap - bar_cl:.1f} pts below VWAP ({vwap:.2f}) with oversold 5m RSI ({features['rsi_5m']:.1f}) turning up."
                score = 0.95 + (vwap - bar_cl) / max(1.0, atr5) * 0.2
            elif (
                allowed_dir in ("short", "both")
                and (bar_cl - vwap) >= ext_pts
                and bar_cl < bar_op
                and features["rsi_5m"] >= 66.0
            ):
                matched_dir = "Short"
                summary = f"Price stretched {bar_cl - vwap:.1f} pts above VWAP ({vwap:.2f}) with overbought 5m RSI ({features['rsi_5m']:.1f}) turning down."
                score = 0.95 + (bar_cl - vwap) / max(1.0, atr5) * 0.2

        if matched_dir is not None:
            ref_entry = ask if matched_dir == "Long" else bid
            if order_type == "Limit":
                # Slight passive edge (2 ticks inside) for Limit setups
                ref_entry = ref_entry - 0.50 if matched_dir == "Long" else ref_entry + 0.50
            ent, stp, tgt = _build_bracket_levels(
                matched_dir,
                ref_entry,
                atr5,
                float(setup["atr_stop_mult"]),
                float(setup["atr_target_mult"]),
                qty,
                r,
            )
            candidates.append(
                SetupCandidate(
                    setup_id=setup["id"],
                    setup_name=setup["name"],
                    family=family,
                    direction=matched_dir,
                    order_type=order_type,
                    qty=qty,
                    suggested_entry=ent,
                    suggested_stop=stp,
                    suggested_target=tgt,
                    trigger_summary=summary,
                    score=round(score, 3),
                    features=features,
                )
            )

    candidates.sort(key=lambda c: c.score, reverse=True)
    return features, candidates
