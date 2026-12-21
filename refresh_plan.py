"""When each metric should be fetched again.

The Pages site used to rebuild on a fixed 12-hour cron and stamp
``next_refresh_ts = now + 12h``. A merge at 06:06 Asia/Taipei therefore
pushed the countdown to 18:06, and a missed GitHub cron (they are
best-effort) left quotes untouched until the next stamp. This module
is the clock instead: a fixed 30-minute grid, publish windows for
official series, and a short snapshot gap for live quotes.

Pure functions only. Network I/O stays in data_fetcher / build_static.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
TAIPEI = ZoneInfo("Asia/Taipei")
UTC = timezone.utc

# GitHub cron is ``*/30 * * * *``. The countdown uses the same grid, so a
# deploy in the middle of a slot cannot push the next check out by hours.
POLL_SECONDS = 30 * 60
LIVE_SNAPSHOT_GAP = timedelta(minutes=25)
LIVE_STALE_AGE = timedelta(minutes=90)
# After Globex opens (Sunday 18:00 ET and the Mon–Thu 18:00 reopen), Yahoo
# often still shows the prior session's last print for a while. Keep that
# close from flipping to stale until a new stamp has had time to arrive.
LIVE_OPEN_GRACE = timedelta(minutes=120)
PRIOR_CLOSE_SLACK = timedelta(minutes=45)
WINDOW_RETRY_GAP = timedelta(minutes=20)
CATCHUP_GAP = timedelta(hours=2)
JMIC_CHECK_GAP = timedelta(hours=12)
# BofA Bull & Bear is a weekly Flow Show print. A second news headline inside
# this window is the same print (Dec 6 → Dec 11 was 5 days, so 4 still separates
# those weeks). A one-step move above 2.0 is not a print: the Dec 19 Bing
# snippet jumped from 5.6 to 9.4.
BOFA_MIN_NEW_PRINT_DAYS = 4
BOFA_REVISION_TOLERANCE = 0.3
BOFA_MAX_STEP = 2.0

# NYSE full closures. Globex is also treated as shut on these dates for the
# *scheduled* snapshot; the page button still requests a quote.
HOLIDAYS = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),
        date(2027, 7, 5),
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),
    }
)

ORDER = [
    "cds",
    "us2y",
    "us10y",
    "fed",
    "zq",
    "sr3",
    "wti",
    "brent",
    "gold",
    "silver",
    "copper",
    "jmic",
    "vix",
    "vix3m",
    "aaii",
    "cboe_pcr",
    "dealer_gex",
    "spx_breadth_50",
    "naaim",
    "margin_debt",
    "insider_ratio",
    "bofa_bb",
    "liq_score",
    "net_liq",
    "walcl",
    "tga",
    "rrp",
    "reserves",
    "srf",
    "hy_oas",
    "nfci",
]


@dataclass(frozen=True)
class Spec:
    cadence: str  # live, daily, weekly, monthly
    session: str | None = None  # globex, vix, cash
    yahoo: str | None = None
    spot: str | None = None


SPECS: dict[str, Spec] = {
    "wti": Spec("live", "globex", yahoo="CL=F"),
    "brent": Spec("live", "globex", yahoo="BZ=F"),
    "gold": Spec("live", "globex", yahoo="GC=F", spot="XAU"),
    "silver": Spec("live", "globex", yahoo="SI=F", spot="XAG"),
    "copper": Spec("live", "globex", yahoo="HG=F", spot="HG"),
    "vix": Spec("live", "vix", yahoo="^VIX"),
    "vix3m": Spec("live", "vix", yahoo="^VIX3M"),
    "zq": Spec("live", "globex"),
    # Headline is the daily SOFR−IORB spread. The SR3 contract strip is still
    # attached to the metric, but the quote itself is not an intraday print.
    "sr3": Spec("daily"),
    # Yahoo ^TNX (CBOE 10-year yield index) ticks through the cash session.
    # The official Treasury CMT is a separate once-a-day print; us2y uses that.
    "us10y": Spec("live", "cash", yahoo="^TNX"),
    "us2y": Spec("daily"),
    "fed": Spec("daily"),
    "cds": Spec("daily"),
    "cboe_pcr": Spec("daily"),
    "dealer_gex": Spec("daily"),
    "spx_breadth_50": Spec("daily"),
    "aaii": Spec("weekly"),
    "naaim": Spec("weekly"),
    "bofa_bb": Spec("weekly"),
    "jmic": Spec("weekly"),
    "margin_debt": Spec("monthly"),
    "insider_ratio": Spec("monthly"),
    # Derived on every fetch from the component series. They are due only
    # while missing; after that they move when a component is fetched.
    "liq_score": Spec("daily"),
    "net_liq": Spec("daily"),
    "walcl": Spec("weekly"),
    "tga": Spec("daily"),
    "rrp": Spec("daily"),
    "reserves": Spec("weekly"),
    "srf": Spec("daily"),
    "hy_oas": Spec("daily"),
    "nfci": Spec("weekly"),
}

LIVE_KEYS = [key for key in ORDER if SPECS[key].cadence == "live"]
_REFRESH_ID = re.compile(r"[A-Za-z0-9._:-]{1,80}")


def clean_refresh_id(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if not _REFRESH_ID.fullmatch(text):
        raise ValueError(
            "refresh_id must be 1-80 characters of letters, digits, dot, underscore, colon, or hyphen"
        )
    return text


def next_poll_ts(now: datetime) -> float:
    """Unix time of the next 30-minute UTC boundary strictly after ``now``."""
    epoch = now.astimezone(UTC).timestamp()
    return (math.floor(epoch / POLL_SECONDS) + 1) * POLL_SECONDS


def to_et(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(ET)


def parse_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iso_utc(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def et_day_from_unix(ts: int | float) -> str:
    return datetime.fromtimestamp(int(ts), tz=ET).strftime("%Y-%m-%d")


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in HOLIDAYS


def previous_trading_day(day: date) -> date:
    day = day - timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def latest_trading_day(day: date) -> date:
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def last_session_close(session: str | None, now: datetime) -> datetime | None:
    """When the session is closed, the clock time it most recently ended.

    ``None`` while the session is open, or when the session name is unknown.
    A live quote from well before this instant was not the closing print.
    """
    if not session or session_open(session, now):
        return None
    et = to_et(now)
    minutes = et.hour * 60 + et.minute
    day = et.date()

    def at(d: date, hour: int, minute: int) -> datetime:
        return datetime(d.year, d.month, d.day, hour, minute, tzinfo=ET)

    if session == "cash":
        if is_trading_day(day) and minutes >= 17 * 60:
            return at(day, 17, 0)
        return at(previous_trading_day(day), 17, 0)
    if session == "vix":
        if is_trading_day(day) and minutes >= 16 * 60 + 15:
            return at(day, 16, 15)
        if is_trading_day(day) and 9 * 60 + 15 <= minutes < 9 * 60 + 30:
            return at(day, 9, 15)
        if is_trading_day(day) and minutes < 3 * 60 + 15:
            return at(previous_trading_day(day), 16, 15)
        return at(previous_trading_day(day), 16, 15)
    if session == "globex":
        wd = et.weekday()
        if wd == 5:
            return at(day - timedelta(days=1), 17, 0)
        if wd == 6 and minutes < 18 * 60:
            return at(day - timedelta(days=2), 17, 0)
        if wd == 4 and minutes >= 17 * 60:
            return at(day, 17, 0)
        if wd < 4 and 17 * 60 <= minutes < 18 * 60:
            return at(day, 17, 0)
        return None
    return None


def session_opened_at(session: str | None, now: datetime) -> datetime | None:
    """Clock time the current open session started, or ``None`` if closed."""
    if not session_open(session, now):
        return None
    et = to_et(now)
    minutes = et.hour * 60 + et.minute
    day = et.date()

    def at(d: date, hour: int, minute: int) -> datetime:
        return datetime(d.year, d.month, d.day, hour, minute, tzinfo=ET)

    if session == "globex":
        if et.weekday() == 6 or minutes >= 18 * 60:
            return at(day, 18, 0)
        prev = day - timedelta(days=1)
        return at(prev, 18, 0)
    if session == "cash":
        return at(day, 8, 0)
    if session == "vix":
        if minutes < 9 * 60 + 30:
            return at(day, 3, 15)
        return at(day, 9, 30)
    return None


def globex_prior_close(now: datetime) -> datetime | None:
    """Most recent Globex halt/close before the current open session."""
    et = to_et(now)
    day = et.date()
    if et.weekday() == 6:
        friday = day - timedelta(days=2)
        return datetime(friday.year, friday.month, friday.day, 17, 0, tzinfo=ET)
    if et.weekday() == 0 and (et.hour * 60 + et.minute) < 17 * 60:
        friday = day - timedelta(days=3)
        return datetime(friday.year, friday.month, friday.day, 17, 0, tzinfo=ET)
    return datetime(day.year, day.month, day.day, 17, 0, tzinfo=ET)


def session_open(session: str | None, now: datetime) -> bool:
    if not session:
        return False
    et = to_et(now)
    minutes = et.hour * 60 + et.minute
    if session == "globex":
        # CME Globex: Sun 18:00 ET through Fri 17:00 ET, Mon–Thu halt 17:00–18:00.
        wd = et.weekday()
        if wd == 5 or not _globex_calendar_open(et.date()):
            return False
        if wd == 6:
            return minutes >= 18 * 60
        if wd == 4 and minutes >= 17 * 60:
            return False
        if wd < 4 and 17 * 60 <= minutes < 18 * 60:
            return False
        return True
    if not is_trading_day(et.date()):
        return False
    if session == "vix":
        # Cboe disseminates VIX ~03:15–09:15 and 09:30–16:15 ET.
        if 3 * 60 + 15 <= minutes < 9 * 60 + 15:
            return True
        return 9 * 60 + 30 <= minutes < 16 * 60 + 15
    if session == "cash":
        # On-the-run Treasury cash window used for the ^TNX index.
        return 8 * 60 <= minutes < 17 * 60
    return False


def _globex_calendar_open(day: date) -> bool:
    """False on NYSE holidays. Sunday evening (next day's session) is allowed
    when Sunday itself is not the holiday; Monday's holiday shuts that evening
    via ``session_open`` checking Sunday separately only by clock."""
    if day.weekday() == 6:
        return True
    return day not in HOLIDAYS


def metrics_of(doc: dict[str, Any] | None) -> dict[str, Any]:
    if not doc:
        return {}
    if isinstance(doc.get("metrics"), dict) and "payload" not in doc:
        return doc["metrics"]
    payload = doc.get("payload")
    if isinstance(payload, dict) and isinstance(payload.get("metrics"), dict):
        return payload["metrics"]
    if isinstance(doc.get("metrics"), dict):
        return doc["metrics"]
    return {}


def _recent(state: dict[str, str] | None, key: str, now: datetime, gap: timedelta) -> bool:
    if not state:
        return False
    seen = parse_ts(state.get(key))
    if seen is None:
        return False
    return now - seen < gap


def _shift_month(year: int, month: int, delta: int) -> str:
    month += delta
    while month <= 0:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return f"{year:04d}-{month:02d}"


def _minutes(et: datetime) -> int:
    return et.hour * 60 + et.minute


def _posted_session(et: datetime, post_h: int, post_m: int) -> date:
    """Last trading day whose daily print should already be on the source."""
    day = et.date()
    posted_today = is_trading_day(day) and (et.hour, et.minute) >= (post_h, post_m)
    if posted_today:
        return day
    if is_trading_day(day):
        return previous_trading_day(day)
    return latest_trading_day(day)


def last_published_trading_day(now: datetime, post_hour: int = 18, post_minute: int = 0) -> date:
    """Last session whose end-of-day close should already exist."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return _posted_session(to_et(now), post_hour, post_minute)


def _window(et: datetime, start_min: int, end_min: int, needed_day: date, as_of: str) -> bool:
    if not is_trading_day(et.date()):
        return False
    if not (start_min <= _minutes(et) <= end_min):
        return False
    return as_of < needed_day.isoformat()


def _detail_us2y(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Treasury: quotes ~15:30 ET, file usually up by 18:00 ET. Poll from 15:30
    # through 20:00 so an early post is caught; after that, 2h catch-up.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")
    guaranteed = _posted_session(et, 18, 0).isoformat()
    behind = as_of < guaranteed
    in_window = _window(et, 15 * 60 + 30, 20 * 60, et.date(), as_of)
    return behind, in_window, guaranteed


def _status_us2y(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_us2y(metric, now)
    return behind, in_window


def _detail_sofr(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # SOFR for session D is published the next business morning at about 08:00 ET.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")
    day = et.date()
    published_today = is_trading_day(day) and (et.hour, et.minute) >= (8, 0)
    if published_today:
        pub_day = day
    elif is_trading_day(day):
        pub_day = previous_trading_day(day)
    else:
        pub_day = latest_trading_day(day)
    guaranteed = previous_trading_day(pub_day)
    behind = as_of < guaranteed.isoformat()
    releasing = previous_trading_day(day) if is_trading_day(day) else guaranteed
    in_window = _window(et, 7 * 60 + 50, 11 * 60, releasing, as_of)
    return behind, in_window, guaranteed.isoformat()


def _status_sofr(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_sofr(metric, now)
    return behind, in_window


def _detail_fed(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # EFFR for session D is published the next business morning ~09:00 ET.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")
    day = et.date()
    published_today = is_trading_day(day) and (et.hour, et.minute) >= (9, 0)
    if published_today:
        pub_day = day
    elif is_trading_day(day):
        pub_day = previous_trading_day(day)
    else:
        pub_day = latest_trading_day(day)
    guaranteed = previous_trading_day(pub_day)
    behind = as_of < guaranteed.isoformat()
    # The print being released this morning is the previous trading day's rate.
    releasing = previous_trading_day(day) if is_trading_day(day) else guaranteed
    in_window = _window(et, 8 * 60 + 50, 11 * 60 + 30, releasing, as_of)
    return behind, in_window, guaranteed.isoformat()


def _status_fed(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_fed(metric, now)
    return behind, in_window


def _detail_cboe(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # End-of-day equity put/call file. Usually up by ~18:00 ET; poll 17:30–22:00.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")
    guaranteed = _posted_session(et, 18, 30).isoformat()
    behind = as_of < guaranteed
    in_window = _window(et, 17 * 60 + 30, 22 * 60, et.date(), as_of)
    return behind, in_window, guaranteed


def _status_cboe(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_cboe(metric, now)
    return behind, in_window


def _detail_gex(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # SPX/SPY open interest settles after the cash close. Poll like cboe_pcr.
    return _detail_cboe(metric, now)


def _status_gex(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_gex(metric, now)
    return behind, in_window


def _detail_breadth(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Equal-weight S&P 500 breadth from daily closes. Ready after the cash close.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    guaranteed = _posted_session(et, 18, 0).isoformat()
    behind = as_of < guaranteed
    in_window = _window(et, 17 * 60 + 30, 22 * 60, et.date(), as_of)
    return behind, in_window, guaranteed


def _status_breadth(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_breadth(metric, now)
    return behind, in_window


def _detail_cds(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # WorldGovernmentBonds is a daily close series and does not publish a clock.
    # Treat a missing weekday as catch-up after 22:00 ET, and poll 16:00–23:30.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    guaranteed = _posted_session(et, 22, 0).isoformat()
    behind = as_of < guaranteed
    in_window = _window(et, 16 * 60, 23 * 60 + 30, et.date(), as_of)
    return behind, in_window, guaranteed


def _status_cds(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_cds(metric, now)
    return behind, in_window


def _last_weekday_before(moment: datetime, weekday: int, hour: int, minute: int) -> date:
    """Most recent ``weekday`` (Mon=0) whose clock time has already passed."""
    et = to_et(moment)
    day = et.date()
    delta = (day.weekday() - weekday) % 7
    candidate = day - timedelta(days=delta)
    stamp = datetime.combine(candidate, time(hour, minute), tzinfo=ET)
    if et < stamp:
        candidate -= timedelta(days=7)
    return candidate


def _detail_aaii(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Survey closes Wednesday 23:59 ET. Results are posted Thursday morning.
    # The table dates the row by that Wednesday (observed as_of 2026-12-02).
    # Guaranteed once Thursday 12:00 ET has passed. Window is Thursday 08:00–16:30.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")
    thursday = _last_weekday_before(now, 3, 12, 0)
    guaranteed = (thursday - timedelta(days=1)).isoformat()
    behind = as_of < guaranteed
    in_window = False
    if et.weekday() == 3 and 8 * 60 <= _minutes(et) <= 16 * 60 + 30:
        this_wed = et.date() - timedelta(days=1)
        in_window = as_of < this_wed.isoformat()
    return behind, in_window, guaranteed


def _status_aaii(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_aaii(metric, now)
    return behind, in_window


def _detail_naaim(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Managers report Wednesday's close. The number is released Thursday
    # (about 10:00 ET; holidays can slip to Friday). StockCharts may stamp
    # Thursday or Friday, so the guaranteed minimum is that Wednesday.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")
    thursday = _last_weekday_before(now, 3, 16, 0)
    guaranteed = (thursday - timedelta(days=1)).isoformat()
    behind = as_of < guaranteed
    in_window = False
    if et.weekday() == 3 and 9 * 60 + 30 <= _minutes(et) <= 16 * 60 + 30:
        this_wed = et.date() - timedelta(days=1)
        in_window = as_of < this_wed.isoformat()
    elif et.weekday() == 4 and 9 * 60 + 30 <= _minutes(et) <= 16 * 60 + 30:
        this_wed = et.date() - timedelta(days=2)
        in_window = as_of < this_wed.isoformat()
    return behind, in_window, guaranteed


def _status_naaim(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_naaim(metric, now)
    return behind, in_window


def _detail_bofa(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Flow Show is weekly, typically Thursday evening through Friday morning ET.
    # Our feed is a news echo, so a print older than 8 days is catch-up.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    expected = (et.date() - timedelta(days=8)).isoformat()
    try:
        age = (et.date() - date.fromisoformat(as_of)).days
    except ValueError:
        age = 99
    behind = age > 8
    in_window = False
    if et.weekday() == 3 and et.hour >= 18:
        in_window = as_of < et.date().isoformat()
    elif et.weekday() == 4 and et.hour < 20:
        thursday = et.date() - timedelta(days=1)
        in_window = as_of < thursday.isoformat()
    return behind, in_window, expected


def _status_bofa(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_bofa(metric, now)
    return behind, in_window


def _detail_margin(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # FINRA publishes month M in the third week of M+1. Guaranteed on day 22.
    # Days 15–25 poll for M (the previous calendar month) on the 2h catch-up.
    et = to_et(now)
    ym = str(metric.get("as_of") or "")[:7]
    if et.day >= 22:
        guaranteed = _shift_month(et.year, et.month, -1)
    else:
        guaranteed = _shift_month(et.year, et.month, -2)
    target = guaranteed
    if 15 <= et.day <= 25:
        target = max(target, _shift_month(et.year, et.month, -1))
    behind = ym < target
    return behind, False, target


def _status_margin(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_margin(metric, now)
    return behind, in_window


def _detail_h41(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # H.4.1 (WALCL, reserve balances) is the Wednesday level, released
    # Thursday about 16:15 ET. FRED often follows the same evening.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    guaranteed = (_last_weekday_before(now, 3, 16, 15) - timedelta(days=1)).isoformat()
    behind = as_of < guaranteed
    in_window = False
    if et.weekday() == 3 and 16 * 60 <= _minutes(et) <= 21 * 60:
        this_wed = (et.date() - timedelta(days=1)).isoformat()
        in_window = as_of < this_wed
    return behind, in_window, guaranteed


def _status_h41(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_h41(metric, now)
    return behind, in_window


def _detail_nfci(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Chicago Fed releases NFCI on Wednesday for the week ending the prior Friday.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    guaranteed = (_last_weekday_before(now, 2, 10, 0) - timedelta(days=5)).isoformat()
    behind = as_of < guaranteed
    in_window = False
    if et.weekday() == 2 and 8 * 60 + 30 <= _minutes(et) <= 16 * 60:
        this_friday = (et.date() - timedelta(days=5)).isoformat()
        in_window = as_of < this_friday
    return behind, in_window, guaranteed


def _status_nfci(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_nfci(metric, now)
    return behind, in_window


def _detail_afternoon_daily(
    metric: dict[str, Any],
    now: datetime,
    start_min: int,
    end_min: int,
) -> tuple[bool, bool, str]:
    # Yesterday's print is guaranteed by 09:00 ET the next business morning.
    # The afternoon window still tries for today's file when it posts early.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    day = et.date()
    published_today = is_trading_day(day) and (et.hour, et.minute) >= (9, 0)
    if published_today:
        pub_day = day
    elif is_trading_day(day):
        pub_day = previous_trading_day(day)
    else:
        pub_day = latest_trading_day(day)
    guaranteed = previous_trading_day(pub_day).isoformat()
    behind = as_of < guaranteed
    in_window = _window(et, start_min, end_min, et.date(), as_of)
    return behind, in_window, guaranteed


def _status_afternoon_daily(
    metric: dict[str, Any],
    now: datetime,
    start_min: int,
    end_min: int,
) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_afternoon_daily(metric, now, start_min, end_min)
    return behind, in_window


def _detail_tga(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # Daily Treasury Statement for session D is published by 16:00 ET on the
    # next business day. A Monday 09:00 ET clock therefore still expects
    # Thursday's TGA, not Friday's. Keep a 30-minute grace after 16:00 so a
    # just-posted file is not marked stale before the next poll can fetch it.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    day = et.date()
    posted_today = is_trading_day(day) and (et.hour, et.minute) >= (16, 30)
    if posted_today:
        guaranteed_day = previous_trading_day(day)
    else:
        last_publish_day = previous_trading_day(day) if is_trading_day(day) else latest_trading_day(day)
        guaranteed_day = previous_trading_day(last_publish_day)
    guaranteed = guaranteed_day.isoformat()
    behind = as_of < guaranteed
    needed = previous_trading_day(day) if is_trading_day(day) else guaranteed_day
    in_window = _window(et, 15 * 60 + 30, 20 * 60 + 30, needed, as_of)
    return behind, in_window, guaranteed


def _status_tga(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_tga(metric, now)
    return behind, in_window


def _detail_rrp(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # ON RRP and Standing Repo results are an afternoon print. FRED is often
    # same-day and otherwise the next morning.
    return _detail_afternoon_daily(metric, now, 13 * 60, 20 * 60)


def _status_rrp(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_rrp(metric, now)
    return behind, in_window


def _detail_hy(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # ICE BofA high-yield OAS for session D is usually on FRED the next
    # business morning. Same shape as SOFR, later clock.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    day = et.date()
    published_today = is_trading_day(day) and (et.hour, et.minute) >= (10, 0)
    if published_today:
        pub_day = day
    elif is_trading_day(day):
        pub_day = previous_trading_day(day)
    else:
        pub_day = latest_trading_day(day)
    guaranteed = previous_trading_day(pub_day)
    behind = as_of < guaranteed.isoformat()
    releasing = previous_trading_day(day) if is_trading_day(day) else guaranteed
    in_window = _window(et, 9 * 60 + 30, 14 * 60, releasing, as_of)
    return behind, in_window, guaranteed.isoformat()


def _status_hy(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_hy(metric, now)
    return behind, in_window


def _detail_insider(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # GuruFocus labels the series by month. The free headline we can read
    # rolls when the month label changes; intra-month revisions are not polled.
    et = to_et(now)
    ym = str(metric.get("as_of") or "")[:7]
    current = f"{et.year:04d}-{et.month:02d}"
    return ym < current, False, current


def _status_insider(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_insider(metric, now)
    return behind, in_window


def _detail_jmic(metric: dict[str, Any], now: datetime) -> tuple[bool, bool, str]:
    # UKMTO JMIC Advisory Updates publish roughly twice a week plus ad-hoc notes.
    # Mark stale if older than 10 days; is_due() also checks the page at least daily.
    et = to_et(now)
    as_of = str(metric.get("as_of") or "")[:10]
    expected = (et.date() - timedelta(days=10)).isoformat()
    try:
        age = (et.date() - date.fromisoformat(as_of)).days
    except ValueError:
        age = 99
    return age > 10, False, expected


def _status_jmic(metric: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    behind, in_window, _ = _detail_jmic(metric, now)
    return behind, in_window


_DETAIL = {
    "us2y": _detail_us2y,
    "fed": _detail_fed,
    "sr3": _detail_sofr,
    "cboe_pcr": _detail_cboe,
    "dealer_gex": _detail_gex,
    "spx_breadth_50": _detail_breadth,
    "cds": _detail_cds,
    "aaii": _detail_aaii,
    "naaim": _detail_naaim,
    "bofa_bb": _detail_bofa,
    "jmic": _detail_jmic,
    "margin_debt": _detail_margin,
    "insider_ratio": _detail_insider,
    "walcl": _detail_h41,
    "reserves": _detail_h41,
    "nfci": _detail_nfci,
    "tga": _detail_tga,
    "rrp": _detail_rrp,
    "srf": _detail_rrp,
    "hy_oas": _detail_hy,
}

_STATUS = {
    "us2y": _status_us2y,
    "fed": _status_fed,
    "sr3": _status_sofr,
    "cboe_pcr": _status_cboe,
    "dealer_gex": _status_gex,
    "spx_breadth_50": _status_breadth,
    "cds": _status_cds,
    "aaii": _status_aaii,
    "naaim": _status_naaim,
    "bofa_bb": _status_bofa,
    "jmic": _status_jmic,
    "margin_debt": _status_margin,
    "insider_ratio": _status_insider,
    "walcl": _status_h41,
    "reserves": _status_h41,
    "nfci": _status_nfci,
    "tga": _status_tga,
    "rrp": _status_rrp,
    "srf": _status_rrp,
    "hy_oas": _status_hy,
}


def lag(key: str, metric: dict[str, Any] | None, now: datetime) -> tuple[bool, str | None]:
    """Return ``(is_stale, expected_as_of)`` for ``key`` at ``now``.

    Official series reuse each ``_status_*`` ``behind`` flag. Live series are
    stale when their session is open and ``quote_ts`` is missing or older than
    90 minutes (or when the session is closed and ``as_of`` is behind the last
    close date). The first two hours after a Globex open keep the prior
    session's closing stamp from counting as stale.
    """
    spec = SPECS.get(key)
    if spec is None:
        return False, None
    if spec.cadence == "live":
        if session_open(spec.session, now):
            expected = to_et(now).date().isoformat()
            if metric is None or str(metric.get("status") or "") == "error":
                return True, expected
            quote_ts = parse_ts(metric.get("quote_ts"))
            if quote_ts is not None and (now - quote_ts) <= LIVE_STALE_AGE:
                return False, expected
            if _globex_open_grace_holds(spec.session, metric, now, quote_ts):
                return False, expected
            return True, expected
        close = last_session_close(spec.session, now)
        expected = close.date().isoformat() if close is not None else None
        if metric is None or str(metric.get("status") or "") == "error":
            return True, expected
        as_of = str(metric.get("as_of") or "")[:10]
        if expected and as_of and as_of < expected:
            return True, expected
        return False, expected

    detail = _DETAIL.get(key)
    if detail is not None:
        behind, _in_window, expected = detail(metric or {}, now)
        if metric is None or str(metric.get("status") or "") in {"error", "stale"} or metric.get("fetch_error"):
            return True, expected
        return behind, expected

    # Derived series (net_liq, liq_score) carry stale_components from their inputs.
    if metric is None or str(metric.get("status") or "") in {"error", "stale"}:
        return True, None
    if metric.get("stale_components"):
        return True, str(metric.get("expected_as_of") or "") or None
    return False, None


def _globex_open_grace_holds(
    session: str | None,
    metric: dict[str, Any],
    now: datetime,
    quote_ts: datetime | None,
) -> bool:
    """True when a Globex reopen still only has the prior session's close."""
    if session != "globex" or quote_ts is None:
        return False
    opened = session_opened_at(session, now)
    if opened is None or now - opened > LIVE_OPEN_GRACE:
        return False
    prior_close = globex_prior_close(now)
    if prior_close is None:
        return False
    if quote_ts < prior_close - PRIOR_CLOSE_SLACK:
        return False
    as_of = str(metric.get("as_of") or "")[:10]
    close_day = prior_close.astimezone(ET).date().isoformat()
    if as_of and as_of < close_day:
        return False
    return True


def bofa_step_delta(prev: float, new: float) -> float:
    """Absolute one-decimal move between two Bull & Bear readings."""
    return round(abs(round(float(new), 1) - round(float(prev), 1)), 1)


def sanitize_bofa_history(history: list[Any]) -> list[dict[str, Any]]:
    """Drop news-echo points that are not a new weekly Bull & Bear print.

    Same-week headlines (under 4 days) keep the earlier date. A move inside
    0.3 updates that print; a larger same-week move is discarded. A later
    print more than 2.0 away from the prior accepted reading is discarded
    too. That removes the 2026-12-19 value of 9.4 that followed 5.6 on
    2026-12-18, and the next-day copies of 7.4 and 6.1.
    """
    rows: list[tuple[date, dict[str, Any]]] = []
    for point in history or []:
        if not isinstance(point, dict):
            continue
        ds = str(point.get("date") or "")[:10]
        try:
            day = date.fromisoformat(ds)
            value = round(float(point["value"]), 1)
        except (TypeError, ValueError):
            continue
        if not 0.0 <= value <= 10.0:
            continue
        kept = dict(point)
        kept["date"] = ds
        kept["value"] = value
        kept["high"] = value
        kept["low"] = value
        rows.append((day, kept))
    rows.sort(key=lambda item: item[0])

    cleaned: list[dict[str, Any]] = []
    for _day, point in rows:
        if not cleaned:
            cleaned.append(point)
            continue
        prev = cleaned[-1]
        if prev["date"] == point["date"]:
            if bofa_step_delta(prev["value"], point["value"]) <= BOFA_REVISION_TOLERANCE:
                cleaned[-1] = point
            continue
        gap = (date.fromisoformat(point["date"]) - date.fromisoformat(prev["date"])).days
        delta = bofa_step_delta(prev["value"], point["value"])
        if gap < BOFA_MIN_NEW_PRINT_DAYS:
            if 0 < delta <= BOFA_REVISION_TOLERANCE:
                revised = dict(prev)
                revised["value"] = point["value"]
                revised["high"] = point["value"]
                revised["low"] = point["value"]
                cleaned[-1] = revised
            continue
        if delta > BOFA_MAX_STEP:
            continue
        cleaned.append(point)
    return cleaned


def bofa_metric_needs_repair(metric: dict[str, Any] | None) -> bool:
    """True when published bofa_bb history still contains a rejected point."""
    if not isinstance(metric, dict):
        return False
    history = metric.get("history")
    if not isinstance(history, list) or not history:
        return False
    cleaned = sanitize_bofa_history(history)
    if len(cleaned) != len(history):
        return True
    for old, new in zip(history, cleaned):
        if not isinstance(old, dict):
            return True
        if str(old.get("date") or "")[:10] != new["date"]:
            return True
        try:
            if bofa_step_delta(old.get("value"), new["value"]) > 0:
                return True
        except (TypeError, ValueError):
            return True
    if not cleaned:
        return True
    latest = cleaned[-1]
    as_of = str(metric.get("as_of") or "")[:10]
    if as_of and as_of != latest["date"]:
        return True
    try:
        if metric.get("value") is not None and bofa_step_delta(metric.get("value"), latest["value"]) > 0:
            return True
    except (TypeError, ValueError):
        return True
    return False


def is_due(key: str, metric: dict[str, Any] | None, now: datetime, state: dict[str, str] | None = None) -> bool:
    spec = SPECS.get(key)
    if spec is None:
        return False
    if metric is None:
        return True
    if key == "bofa_bb" and bofa_metric_needs_repair(metric):
        # Pages still has the bad point. The merge workflow runs in due mode,
        # so this has to be due even outside Thursday/Friday and inside the
        # 2-hour catch-up gap.
        return True
    # A published error has no reading to keep. Retry on the next poll instead
    # of waiting out the 2-hour catch-up that applies to a stale-but-valid print.
    if str(metric.get("status") or "") == "error":
        return True
    if metric.get("fetch_error"):
        return not _recent(state, key, now, WINDOW_RETRY_GAP)
    if spec.cadence == "live":
        if session_open(spec.session, now):
            fetched = parse_ts(metric.get("fetched_at"))
            stamped = parse_ts((state or {}).get(key))
            latest = max([t for t in (fetched, stamped) if t is not None], default=None)
            if latest is None:
                return True
            return now - latest >= LIVE_SNAPSHOT_GAP
        # The session already ended. If the stored quote is from well before
        # that close, a missed poll never captured the closing print (us10y
        # stayed on an 08:22 ET tick). Look once after the close, and for two
        # hours more if that print is still early.
        close = last_session_close(spec.session, now)
        quote_ts = parse_ts(metric.get("quote_ts"))
        if close is None or quote_ts is None or quote_ts >= close - timedelta(minutes=20):
            return False
        fetched = parse_ts(metric.get("fetched_at"))
        stamped = parse_ts((state or {}).get(key))
        attempted = max([t for t in (fetched, stamped) if t is not None], default=None)
        if attempted is not None and attempted >= close and now > close + timedelta(hours=2):
            return False
        return not _recent(state, key, now, WINDOW_RETRY_GAP)
    status = _STATUS.get(key)
    if status is None:
        return False
    behind, in_window = status(metric, now)
    if not behind and not in_window:
        if key == "jmic":
            # Check UKMTO at least daily (every 12h) so ad-hoc notes and new
            # Advisory Updates are caught promptly without marking it stale.
            fetched = parse_ts(metric.get("fetched_at"))
            stamped = parse_ts((state or {}).get(key))
            latest = max([t for t in (fetched, stamped) if t is not None], default=None)
            if latest is None:
                return True
            return now - latest >= JMIC_CHECK_GAP
        return False
    gap = WINDOW_RETRY_GAP if in_window else CATCHUP_GAP
    return not _recent(state, key, now, gap)


def due_keys(doc: dict[str, Any] | None, now: datetime, state: dict[str, str] | None = None) -> list[str]:
    metrics = metrics_of(doc)
    due: list[str] = []
    for key in ORDER:
        metric = metrics.get(key)
        if metric is None or is_due(key, metric, now, state):
            due.append(key)
    return due


def classify_freshness(key: str, metric: dict[str, Any], now: datetime) -> str:
    spec = SPECS.get(key)
    if spec is None or spec.cadence != "live":
        return "official"
    quote_ts = parse_ts(metric.get("quote_ts"))
    open_now = session_open(spec.session, now)
    # Never demote an open-session live quote to last_close by comparing
    # quote_ts to the build clock; the page's quoteFreshness handles live age.
    if open_now and (quote_ts is not None or metric.get("freshness") == "live"):
        return "live"
    return "last_close"


def annotate(metric: dict[str, Any], now: datetime, *, fetched: bool = False) -> dict[str, Any]:
    key = str(metric.get("key") or "")
    spec = SPECS.get(key)
    if spec is None:
        return metric
    metric["cadence"] = spec.cadence
    if spec.session:
        metric["session"] = spec.session
    if spec.yahoo:
        metric["yahoo_symbol"] = spec.yahoo
    if spec.spot:
        metric["spot_code"] = spec.spot
    metric["freshness"] = classify_freshness(key, metric, now)
    is_stale, expected_as_of = lag(key, metric, now)
    metric["stale"] = bool(is_stale)
    if expected_as_of:
        metric["expected_as_of"] = expected_as_of
    else:
        metric.pop("expected_as_of", None)
    if fetched:
        stamp = iso_utc(now)
        metric["fetched_at"] = stamp
        if str(metric.get("status") or "") != "error" and not metric.get("fetch_error"):
            metric["last_ok_at"] = stamp
    return metric


def materially_changed(old: dict[str, Any] | None, new: dict[str, Any] | None) -> bool:
    if old is None or new is None:
        return old != new
    if str(old.get("as_of") or "") != str(new.get("as_of") or ""):
        return True
    if bool(old.get("stale")) != bool(new.get("stale")):
        return True
    if bool(old.get("fetch_error")) != bool(new.get("fetch_error")):
        return True
    if old.get("update_number") != new.get("update_number"):
        return True
    if (old.get("latest_ad_hoc") or {}).get("pdf_url") != (new.get("latest_ad_hoc") or {}).get("pdf_url"):
        return True
    old_v, new_v = old.get("value"), new.get("value")
    if old_v is None or new_v is None:
        return old_v != new_v
    try:
        decimals = int(new.get("decimals") if new.get("decimals") is not None else 4)
        return round(float(old_v), decimals) != round(float(new_v), decimals)
    except (TypeError, ValueError):
        return old_v != new_v
