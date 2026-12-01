"""US/CME equity-index holiday calendar, RTH/flatten guards, and Tier-1 macro blackouts."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests

from .config import HardSafetyRails

ET_TZ = ZoneInfo("America/New_York")

# Tier-1 US economic releases that cause violent MNQ whipsaws
TIER1_MAJOR_KEYWORDS = (
    "fomc",
    "federal funds rate",
    "fed interest rate",
    "fed chair",
    "powell",
    "consumer price index",
    "cpi",
    "nonfarm payroll",
    "non-farm payroll",
    "employment situation",
)

TIER1_STANDARD_KEYWORDS = (
    "producer price index",
    "ppi",
    "pce price",
    "core pce",
    "personal consumption",
    "gross domestic product",
    "gdp",
    "retail sales",
    "ism manufacturing",
    "ism services",
    "ism non-manufacturing",
    "unemployment rate",
    "initial jobless claims",
    "jolts",
    "adp nonfarm",
    "michigan consumer sentiment",
    "durable goods",
)

US_COUNTRY_CODES = frozenset({"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA"})

DEFAULT_RSS_FEEDS = (
    ("CNBC Markets", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    ("MarketWatch Top", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
)


def to_et(dt: datetime | None = None) -> datetime:
    if dt is None:
        return datetime.now(ET_TZ)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).astimezone(ET_TZ)
    return dt.astimezone(ET_TZ)


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm (Computus) for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_fixed(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def us_equity_holidays(year: int) -> dict[date, str]:
    """Return US/CME equity-index RTH full-closure holidays for a given year."""
    easter = _easter_sunday(year)
    holidays: dict[date, str] = {
        _observed_fixed(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 1, 0, 3): "Martin Luther King Jr. Day",
        _nth_weekday(year, 2, 0, 3): "Presidents' Day",
        easter - timedelta(days=2): "Good Friday",
        _last_weekday(year, 5, 0): "Memorial Day",
        _observed_fixed(year, 6, 19): "Juneteenth",
        _observed_fixed(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving Day",
        _observed_fixed(year, 12, 25): "Christmas Day",
    }
    # If Jan 1 of next year falls on Saturday, Dec 31 of `year` is observed
    next_ny = _observed_fixed(year + 1, 1, 1)
    if next_ny.year == year:
        holidays[next_ny] = "New Year's Day (Observed)"
    return holidays


def us_equity_early_closes(year: int) -> dict[date, str]:
    """Return US/CME equity-index 1:00 PM ET early-close dates for a given year."""
    early: dict[date, str] = {}
    holidays = us_equity_holidays(year)

    # Day after Thanksgiving (Black Friday)
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    early[thanksgiving + timedelta(days=1)] = "Day After Thanksgiving (1:00 PM ET Close)"

    # July 3 if weekday and not already a holiday
    july3 = date(year, 7, 3)
    if july3.weekday() < 5 and july3 not in holidays:
        early[july3] = "Independence Day Eve (1:00 PM ET Close)"

    # Christmas Eve (Dec 24) if weekday and not already a holiday
    xmas_eve = date(year, 12, 24)
    if xmas_eve.weekday() < 5 and xmas_eve not in holidays:
        early[xmas_eve] = "Christmas Eve (1:00 PM ET Close)"

    return early


@dataclass(frozen=True)
class SessionStatus:
    now_et: datetime
    trade_date: str
    is_trading_day: bool
    is_early_close: bool
    holiday_name: str | None
    rth_open: datetime | None
    rth_close: datetime | None
    no_new_entries_at: datetime | None
    hard_flatten_at: datetime | None
    is_rth_open: bool
    is_entry_window_open: bool
    should_hard_flatten: bool
    session_bucket: str
    reason: str


def session_bucket(now_et: datetime) -> str:
    t = now_et.time()
    if t < time(9, 30):
        return "premarket"
    if t < time(10, 15):
        return "open_drive"
    if t < time(11, 30):
        return "mid_morning"
    if t < time(13, 30):
        return "lunch_chop"
    if t < time(15, 0):
        return "afternoon"
    if t < time(16, 0):
        return "power_hour"
    return "after_hours"


def get_session_status(
    now: datetime | None = None,
    rails: HardSafetyRails | None = None,
) -> SessionStatus:
    """Evaluate RTH open, holiday/early-close status, entry window, and flatten triggers."""
    r = rails or HardSafetyRails()
    dt = to_et(now)
    d = dt.date()
    trade_date = d.isoformat()

    if d.weekday() >= 5:
        return SessionStatus(
            now_et=dt,
            trade_date=trade_date,
            is_trading_day=False,
            is_early_close=False,
            holiday_name="Weekend",
            rth_open=None,
            rth_close=None,
            no_new_entries_at=None,
            hard_flatten_at=None,
            is_rth_open=False,
            is_entry_window_open=False,
            should_hard_flatten=True,
            session_bucket="closed",
            reason="Weekend — CME equity RTH closed",
        )

    holidays = us_equity_holidays(d.year)
    if d in holidays:
        hname = holidays[d]
        return SessionStatus(
            now_et=dt,
            trade_date=trade_date,
            is_trading_day=False,
            is_early_close=False,
            holiday_name=hname,
            rth_open=None,
            rth_close=None,
            no_new_entries_at=None,
            hard_flatten_at=None,
            is_rth_open=False,
            is_entry_window_open=False,
            should_hard_flatten=True,
            session_bucket="closed",
            reason=f"US/CME Holiday ({hname}) — RTH closed",
        )

    early_map = us_equity_early_closes(d.year)
    is_early = d in early_map
    early_name = early_map.get(d)

    rth_open = datetime(d.year, d.month, d.day, r.rth_open_hour, r.rth_open_minute, tzinfo=ET_TZ)
    close_h = r.early_close_hour if is_early else r.rth_close_hour
    close_m = r.early_close_minute if is_early else r.rth_close_minute
    rth_close = datetime(d.year, d.month, d.day, close_h, close_m, tzinfo=ET_TZ)
    no_new_entries_at = rth_close - timedelta(minutes=r.no_new_entries_minutes_before_close)
    hard_flatten_at = rth_close - timedelta(minutes=r.hard_flatten_minutes_before_close)

    in_rth = rth_open <= dt < rth_close
    entry_open = rth_open <= dt < no_new_entries_at
    # Hard flatten if we're within 5 minutes of close OR outside RTH completely (never hold overnight!)
    must_flatten = (dt >= hard_flatten_at) or (dt < rth_open)

    if dt < rth_open:
        reason = "Pre-market (waiting for 9:30 AM ET RTH open)"
    elif dt >= rth_close:
        reason = "After-hours (RTH closed — no overnight holds)"
    elif dt >= hard_flatten_at:
        reason = "Pre-close hard flatten window (no overnight holds)"
    elif dt >= no_new_entries_at:
        reason = "Final 15 min before close (no new entries; managing open risk only)"
    elif is_early:
        reason = f"RTH open ({early_name})"
    else:
        reason = "US RTH active"

    return SessionStatus(
        now_et=dt,
        trade_date=trade_date,
        is_trading_day=True,
        is_early_close=is_early,
        holiday_name=early_name,
        rth_open=rth_open,
        rth_close=rth_close,
        no_new_entries_at=no_new_entries_at,
        hard_flatten_at=hard_flatten_at,
        is_rth_open=in_rth,
        is_entry_window_open=entry_open,
        should_hard_flatten=must_flatten,
        session_bucket=session_bucket(dt),
        reason=reason,
    )


def _parse_iso_dt(raw: str) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ET_TZ)


def build_macro_blackout_windows(
    economic_events: list[dict[str, Any]],
    *,
    trade_date: str | None = None,
    rails: HardSafetyRails | None = None,
) -> list[dict[str, Any]]:
    """Filter NinjaTrader `economic_calendar` rows into Tier-1 US intraday blackout windows."""
    r = rails or HardSafetyRails()
    windows: list[dict[str, Any]] = []

    for ev in economic_events:
        country = str(ev.get("country") or "").upper().strip()
        if country not in US_COUNTRY_CODES:
            continue
        name = str(ev.get("eventName") or ev.get("name") or "").strip()
        if not name:
            continue
        lowered = name.lower()
        importance = int(ev.get("importance") or 0)
        is_major = any(k in lowered for k in TIER1_MAJOR_KEYWORDS)
        is_standard = any(k in lowered for k in TIER1_STANDARD_KEYWORDS) or importance >= 3
        if not (is_major or is_standard):
            continue

        dt_et = _parse_iso_dt(str(ev.get("date") or ""))
        if dt_et is None:
            continue
        if trade_date and dt_et.date().isoformat() != trade_date:
            continue

        before_min = r.tier1_major_blackout_before_min if is_major else r.min_macro_blackout_before_min
        after_min = r.tier1_major_blackout_after_min if is_major else r.min_macro_blackout_after_min
        start_et = dt_et - timedelta(minutes=before_min)
        end_et = dt_et + timedelta(minutes=after_min)
        windows.append(
            {
                "event_name": name,
                "tier": "major" if is_major else "tier1",
                "importance": importance,
                "event_time_et": dt_et.isoformat(),
                "start_et": start_et.isoformat(),
                "end_et": end_et.isoformat(),
                "consensus": ev.get("consensusT") or ev.get("consensus"),
                "prior": ev.get("priorT") or ev.get("prior"),
            }
        )

    windows.sort(key=lambda w: w["start_et"])
    return windows


def active_macro_blackout(
    blackout_windows: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return the active blackout window if `now` falls inside one, else None."""
    dt = to_et(now)
    for w in blackout_windows:
        start_dt = _parse_iso_dt(str(w.get("start_et") or ""))
        end_dt = _parse_iso_dt(str(w.get("end_et") or ""))
        if start_dt and end_dt and start_dt <= dt <= end_dt:
            return w
    return None


def fetch_morning_rss_headlines(
    feeds: tuple[tuple[str, str], ...] = DEFAULT_RSS_FEEDS,
    *,
    max_per_feed: int = 5,
    timeout: float = 6.0,
) -> list[dict[str, str]]:
    """Lightweight, fault-tolerant RSS headline fetcher (degrades gracefully if offline)."""
    headlines: list[dict[str, str]] = []
    headers = {"User-Agent": "MNQDemoAgent/1.0 (+macro-brief)"}
    for source, url in feeds:
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code >= 400:
                continue
            root = ET.fromstring(resp.content)
            items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
            count = 0
            for item in items:
                title_el = item.find("title")
                if title_el is None:
                    title_el = item.find("{http://www.w3.org/2005/Atom}title")
                pub_el = item.find("pubDate")
                if pub_el is None:
                    pub_el = item.find("{http://www.w3.org/2005/Atom}updated")
                title = (title_el.text or "").strip() if title_el is not None else ""
                if not title:
                    continue
                headlines.append(
                    {
                        "source": source,
                        "title": title[:220],
                        "published": (pub_el.text or "").strip() if pub_el is not None else "",
                    }
                )
                count += 1
                if count >= max_per_feed:
                    break
        except Exception:
            continue
    return headlines
