"""
Market Indicators Terminal - Financial Data Fetcher
Fetches live market data for:
  [Rates & Credit]
   1. US 5Y Sovereign CDS (WorldGovernmentBonds API)
   2. US 2Y Treasury Yield (Treasury daily yield-curve CSV, FRED DGS2 fallback)
   3. US 10Y Treasury Yield (^TNX via Yahoo Finance)
   4. FED Funds Rate & EFFR (Federal Reserve Bank of New York API)
   5. 30-day Fed Funds futures curve (CBOT ZQ via Yahoo Finance)
   6. SOFR − IORB spread (NY Fed SOFR, FRED IORB); SR3 futures strip kept on the card
  [Energy & Metals]
   7. WTI Crude Oil (CL=F via Yahoo Finance) + 6-month CL monthly curve
   8. Brent Crude Oil (BZ=F via Yahoo Finance) + 6-month BZ monthly curve
   9. Spot Gold XAU/USD (gold-api.com + GC=F curve)
  10. Spot Silver XAG/USD (gold-api.com + SI=F curve)
  11. Spot Copper HG/USD (gold-api.com + HG=F curve)
  [Volatility, Sentiment & Positioning]
  12. CBOE VIX (^VIX via Yahoo Finance)
  13. CBOE VIX3M (^VIX3M via Yahoo Finance)
  14. AAII Investor Sentiment Survey (aaii.com/sentimentsurvey/sent_results)
  15. CBOE Equity Put/Call Ratio (cdn.cboe.com daily options JSON)
  16. Dealer Gamma / GEX (cdn-api.cboe.com delayed SPX options; SPY fallback)
  17. S&P 500 % Above 50-Day MA (Wikipedia constituents + Yahoo daily closes)
  18. NAAIM Exposure Index (StockCharts !NAAIM; official table is paid after 2026-09)
  19. FINRA Margin Debt (FINRA monthly series via thetrading.tools CSV)
  20. Insider Buy/Sell Ratio (GuruFocus USA Overall Market via News RSS)
  21. BofA Bull & Bear Indicator (BofA Flow Show via Google News + Bing News RSS)
  [Liquidity]  see liquidity.py. SOFR−IORB is the sr3 card, not fetched again.
"""

from __future__ import annotations

import calendar
import copy
import csv
import email.utils
import html as html_lib
import http.client
import io
import json
import math
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from breadth import fetch_spx_breadth
from gex import fetch_dealer_gex
from jmic import fetch_jmic
from liquidity import (
    attach_liquidity,
    fetch_hy_oas,
    fetch_nfci,
    fetch_reserves,
    fetch_rrp,
    fetch_srf,
    fetch_tga,
    fetch_walcl,
    fred_series_points,
)
from refresh_plan import (
    BOFA_MAX_STEP,
    BOFA_MIN_NEW_PRINT_DAYS,
    BOFA_REVISION_TOLERANCE,
    LIVE_KEYS,
    ORDER,
    SPECS,
    annotate,
    bofa_step_delta,
    et_day_from_unix,
    is_trading_day,
    iso_utc,
    last_published_trading_day,
    metrics_of,
    sanitize_bofa_history,
    session_open,
    to_et,
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TZ_TAIPEI = timezone(timedelta(hours=8))
CACHE_FILE = Path(__file__).parent / "cache.json"
_YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_MAX_RETRY_AFTER = 15.0


def _prefer_extended_quote(
    regular_ts: Any,
    regular_price: Any,
    intraday: tuple[int, float] | None,
) -> tuple[Any, Any]:
    """Use a pre/post 1-minute bar when it is newer than the regular close."""
    if intraday is None:
        return regular_ts, regular_price
    ts, price = intraday
    if regular_ts is not None and ts <= int(regular_ts):
        return regular_ts, regular_price
    return ts, price


def _parse_retry_after(header_value: str | None, now: datetime | None = None) -> float | None:
    if not header_value:
        return None
    text = str(header_value).strip()
    if not text:
        return None
    try:
        return max(0.0, min(float(text), _MAX_RETRY_AFTER))
    except ValueError:
        pass
    try:
        target = email.utils.parsedate_to_datetime(text)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        ref = now if now is not None else datetime.now(timezone.utc)
        return max(0.0, min((target - ref).total_seconds(), _MAX_RETRY_AFTER))
    except Exception:
        return None


def _yahoo_get_json(path_and_query: str, timeout: int = 15) -> tuple[dict[str, Any], str]:
    """Fetch Yahoo Finance JSON from query1 with query2 fallback."""
    last_exc: Exception | None = None
    for idx, host in enumerate(_YAHOO_HOSTS):
        url = f"https://{host}{path_and_query}"
        try:
            raw = json.loads(_http_get(url, timeout=timeout).decode("utf-8"))
            return raw, ("query1" if idx == 0 else "query2")
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _yahoo_spark_quote(symbol: str) -> tuple[int, float, str] | None:
    """Latest quote from Yahoo's spark endpoint (query1 -> query2) for stale charts."""
    encoded = urllib.parse.quote(symbol, safe="")
    try:
        raw, host = _yahoo_get_json(
            f"/v7/finance/spark?symbols={encoded}&range=1d&interval=1d",
            timeout=12,
        )
    except Exception:
        return None
    rows = (raw.get("spark") or {}).get("result") or []
    if not rows:
        return None
    resp = (rows[0].get("response") or [None])[0]
    meta = (resp or {}).get("meta") or {}
    ts = meta.get("regularMarketTime")
    price = meta.get("regularMarketPrice")
    if ts is None or price is None:
        return None
    return int(ts), float(price), host


def _yahoo_intraday_last(symbol: str) -> tuple[int, float] | None:
    """Last 1-minute trade, including the extended session. None if Yahoo has none."""
    encoded = urllib.parse.quote(symbol, safe="")
    try:
        raw, _host = _yahoo_get_json(
            f"/v8/finance/chart/{encoded}?range=1d&interval=1m&includePrePost=true",
            timeout=15,
        )
    except Exception:
        return None
    result = ((raw.get("chart") or {}).get("result") or [None])[0]
    if not result:
        return None
    timestamps = result.get("timestamp") or []
    closes = (((result.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
    last: tuple[int, float] | None = None
    for ts, close in zip(timestamps, closes):
        if close is None or ts is None:
            continue
        last = (int(ts), float(close))
    return last


def _unix_to_iso(ts: Any) -> str | None:
    if not isinstance(ts, (int, float)):
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _http_get(
    url: str,
    timeout: int = 15,
    extra_headers: dict[str, str] | None = None,
    user_agent: str | None = UA,
    retries: int = 3,
    backoff_base: float = 0.6,
) -> bytes:
    # user_agent=None omits the header so urllib sends its default. FRED stalls
    # on a browser User-Agent; Treasury and Yahoo accept the browser UA.
    headers: dict[str, str] = {}
    if user_agent is not None:
        headers["User-Agent"] = user_agent
    if extra_headers:
        headers.update(extra_headers)
    attempts = max(1, retries + 1)
    last_exc: Exception | None = None
    for attempt in range(attempts):
        delay: float | None = None
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in _RETRYABLE_STATUS or attempt == attempts - 1:
                raise
            delay = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
        ) as exc:
            last_exc = exc
            if attempt == attempts - 1:
                raise
        if delay is None:
            base = backoff_base * (2 ** attempt)
            delay = base + random.uniform(0.0, 0.35 * base)
        time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"no response for {url}")


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    timeout: int = 15,
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    headers = {
        "User-Agent": UA,
        "Content-Type": "application/json; charset=UTF-8",
    }
    if extra_headers:
        headers.update(extra_headers)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_yahoo_series(
    symbol: str,
    key: str,
    category: str,
    name_zh: str,
    name_en: str,
    kanji: str,
    unit: str,
    color: str,
    decimals: int = 2,
    range_str: str = "6mo",
) -> dict[str, Any]:
    encoded = urllib.parse.quote(symbol, safe="")
    raw, chart_host = _yahoo_get_json(
        f"/v8/finance/chart/{encoded}?range={range_str}&interval=1d",
        timeout=15,
    )
    result = raw["chart"]["result"][0]
    meta = result.get("meta", {})
    timestamps = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    closes = quote.get("close") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []

    history: list[dict[str, Any]] = []
    seen_dates: set[str] = set()
    for i, ts in enumerate(timestamps):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        dt_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        h = highs[i] if i < len(highs) and highs[i] is not None else c
        l = lows[i] if i < len(lows) and lows[i] is not None else c
        point = {
            "date": dt_str,
            "value": round(float(c), decimals + 1),
            "high": round(float(h), decimals + 1),
            "low": round(float(l), decimals + 1),
        }
        if dt_str in seen_dates and history:
            history[-1] = point
        else:
            seen_dates.add(dt_str)
            history.append(point)

    if not history:
        raise ValueError(f"Empty history for {symbol}")

    fallbacks: list[str] = []
    if chart_host != "query1":
        fallbacks.append(chart_host)

    regular_ts = meta.get("regularMarketTime")
    regular_price = meta.get("regularMarketPrice")

    now_utc = datetime.now(timezone.utc)
    spec = SPECS.get(key)
    prelim_day = et_day_from_unix(regular_ts) if regular_ts else history[-1]["date"]
    open_now = bool(spec and session_open(spec.session, now_utc))
    expected_day = (
        to_et(now_utc).date().isoformat()
        if open_now
        else last_published_trading_day(now_utc).isoformat()
    )
    quote_age = (now_utc.timestamp() - float(regular_ts)) if isinstance(regular_ts, (int, float)) else float("inf")
    # Futures often omit hasPrePostMarketData even though Globex is live.
    # Pull the 1-minute bar when the session is open and the regular stamp is old,
    # including the first minutes after the Sunday reopen.
    if meta.get("hasPrePostMarketData") or (open_now and quote_age > 20 * 60):
        before_ts = regular_ts
        regular_ts, regular_price = _prefer_extended_quote(
            regular_ts, regular_price, _yahoo_intraday_last(symbol)
        )
        if regular_ts != before_ts:
            fallbacks.append("1m")
            prelim_day = et_day_from_unix(regular_ts) if regular_ts else prelim_day
            quote_age = (
                (now_utc.timestamp() - float(regular_ts))
                if isinstance(regular_ts, (int, float))
                else float("inf")
            )
    if regular_ts is None or prelim_day < expected_day or (open_now and quote_age > 20 * 60):
        spark = _yahoo_spark_quote(symbol)
        if spark is not None:
            spark_ts, spark_price, spark_host = spark
            if regular_ts is None or spark_ts > int(regular_ts):
                regular_ts = spark_ts
                regular_price = spark_price
                fallbacks.append("spark" if spark_host == "query1" else f"spark/{spark_host}")

    current = float(regular_price if regular_price is not None else history[-1]["value"])
    prev_close = history[-2]["value"] if len(history) >= 2 else current
    quote_ts = _unix_to_iso(regular_ts)
    quote_day = history[-1]["date"]
    if regular_ts:
        quote_day = et_day_from_unix(regular_ts)
    rounded = round(current, decimals + 1)
    # A new Globex session must not overwrite the previous day's bar. That was
    # how a Sunday-evening price stayed labelled as Friday's close.
    if quote_day == history[-1]["date"]:
        if abs(history[-1]["value"] - current) > 1e-6:
            history[-1]["value"] = rounded
    elif quote_day > history[-1]["date"]:
        prev_close = history[-1]["value"]
        history.append({"date": quote_day, "value": rounded, "high": rounded, "low": rounded})

    change = current - prev_close
    change_pct = (change / prev_close * 100.0) if prev_close else 0.0
    vals = [p["value"] for p in history]
    source = (
        f"Yahoo Finance ({symbol}, {'+'.join(fallbacks)} fallback)"
        if fallbacks
        else f"Yahoo Finance ({symbol})"
    )

    metric: dict[str, Any] = {
        "key": key,
        "category": category,
        "symbol": symbol,
        "name_zh": name_zh,
        "name_en": name_en,
        "kanji": kanji,
        "unit": unit,
        "decimals": decimals,
        "color": color,
        "value": round(current, decimals),
        "prev_value": round(prev_close, decimals),
        "change": round(change, decimals),
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), decimals),
        "low_period": round(min(vals), decimals),
        "as_of": quote_day,
        "quote_ts": quote_ts,
        "market_state": meta.get("marketState"),
        "source": source,
        "status": "ok",
        "history": history,
    }
    if fallbacks:
        metric["fallback"] = "+".join(fallbacks)
    return metric


def fetch_spot_metal(
    spot_code: str,
    yahoo_proxy: str,
    key: str,
    name_zh: str,
    name_en: str,
    kanji: str,
    unit: str,
    color: str,
    decimals: int = 2,
) -> dict[str, Any]:
    base = fetch_yahoo_series(
        yahoo_proxy, key, "commodities", name_zh, name_en, kanji, unit, color, decimals=decimals, range_str="6mo"
    )
    spot_price = None
    spot_date = base["as_of"]
    spot_err: str | None = None
    try:
        spot_raw = json.loads(_http_get(f"https://api.gold-api.com/price/{spot_code}", timeout=10).decode("utf-8"))
        if spot_raw.get("price") is not None:
            spot_price = float(spot_raw["price"])
            if spot_raw.get("updatedAt"):
                base["quote_ts"] = str(spot_raw["updatedAt"])
                spot_date = str(spot_raw["updatedAt"])[:10]
    except Exception as exc:
        spot_price = None
        spot_err = str(exc)

    if spot_price and base["value"]:
        basis_ratio = spot_price / base["value"]
        if 0.85 <= basis_ratio <= 1.15:
            for p in base["history"]:
                p["value"] = round(p["value"] * basis_ratio, decimals + 1)
                p["high"] = round(p["high"] * basis_ratio, decimals + 1)
                p["low"] = round(p["low"] * basis_ratio, decimals + 1)
            base["history"][-1]["value"] = round(spot_price, decimals + 1)
            prev_val = base["history"][-2]["value"] if len(base["history"]) >= 2 else spot_price
            change = spot_price - prev_val
            change_pct = (change / prev_val * 100.0) if prev_val else 0.0
            vals = [p["value"] for p in base["history"]]
            base["value"] = round(spot_price, decimals)
            base["prev_value"] = round(prev_val, decimals)
            base["change"] = round(change, decimals)
            base["change_pct"] = round(change_pct, 2)
            base["high_period"] = round(max(vals), decimals)
            base["low_period"] = round(min(vals), decimals)
            base["as_of"] = spot_date
            base["symbol"] = f"{spot_code}/USD"
            base["source"] = f"Gold-API Spot ({spot_code}) + YF Curve"
            base.pop("fallback", None)
            return base

    base["fallback"] = "yahoo_futures"
    reason = f": {spot_err}" if spot_err else ""
    base["source"] = f"Yahoo Finance ({yahoo_proxy}, spot fallback{reason})"
    return base


def fetch_us_5y_cds() -> dict[str, Any]:
    page_url = "https://www.worldgovernmentbonds.com/cds-historical-data/united-states/5-years/"
    html = _http_get(page_url, timeout=15).decode("utf-8", "ignore")
    m = re.search(r"var\s+jsGlobalVars\s*=\s*(\{.*?\});", html, re.S)
    if not m:
        raise ValueError("Unable to locate jsGlobalVars on WorldGovernmentBonds")
    gv = json.loads(m.group(1))
    resp_bytes = _http_post_json(
        gv["ENDPOINT"],
        {"GLOBALVAR": gv},
        timeout=15,
        extra_headers={
            "Origin": "https://www.worldgovernmentbonds.com",
            "Referer": page_url,
        },
    )
    data = json.loads(resp_bytes.decode("utf-8", "ignore"))
    res = data.get("result", {})
    quotes = res.get("quote", {})

    if isinstance(quotes, dict):
        ordered = [quotes[k] for k in sorted(quotes.keys(), key=lambda x: int(x))]
    elif isinstance(quotes, list):
        ordered = quotes
    else:
        ordered = []

    history: list[dict[str, Any]] = []
    for item in ordered[-180:]:
        val = item.get("CLOSE_VAL")
        dt = item.get("DATA_VAL")
        if val is None or not dt:
            continue
        v = round(float(val), 2)
        history.append({"date": str(dt)[:10], "value": v, "high": v, "low": v})

    if not history:
        raise ValueError("No CDS quote points returned")

    current = float(res.get("ultimoValore") or history[-1]["value"])
    prev_close = history[-2]["value"] if len(history) >= 2 else current
    change = current - prev_close
    change_pct = (change / prev_close * 100.0) if prev_close else 0.0
    vals = [p["value"] for p in history]
    pd_5y = (1.0 - math.exp(-(current / 10000.0) * 5.0 / 0.6)) * 100.0

    return {
        "key": "cds",
        "category": "rates",
        "symbol": "US5YCDS",
        "name_zh": "美國 5Y 主權 CDS",
        "name_en": "US 5Y SOVEREIGN CDS",
        "kanji": "信",
        "unit": "bps",
        "decimals": 2,
        "color": "#ff2a6d",
        "value": round(current, 2),
        "prev_value": round(prev_close, 2),
        "change": round(change, 2),
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "implied_pd_5y": round(pd_5y, 2),
        "as_of": history[-1]["date"],
        "source": "WorldGovernmentBonds (US 5Y CDS)",
        "status": "ok",
        "history": history,
    }


def _effr_chart_history(daily: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Change points of the rounded effective rate, plus the latest print.

    A step that holds each point until the next date matches the daily series.
    Two years of business days would be about 500 rows; the rate only moves
    by a basis point on a handful of them.
    """
    if not daily:
        return []
    out = [daily[0]]
    for point in daily[1:]:
        prev = out[-1]
        if point["value"] != prev["value"] or point["high"] != prev["high"] or point["low"] != prev["low"]:
            out.append(point)
    if out[-1]["date"] != daily[-1]["date"]:
        out.append(daily[-1])
    return out


def _nyfed_effr_daily(start: str, end: str) -> list[dict[str, Any]]:
    url = (
        "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json"
        f"?startDate={start}&endDate={end}"
    )
    raw = json.loads(_http_get(url, timeout=20).decode("utf-8"))
    rates = raw.get("refRates") or []
    if not rates:
        raise ValueError("Empty NY Fed EFFR response")
    daily: list[dict[str, Any]] = []
    for r in reversed(rates):
        dt = r.get("effectiveDate")
        val = r.get("percentRate")
        if dt is None or val is None:
            continue
        v = round(float(val), 2)
        daily.append({
            "date": dt,
            "value": v,
            "high": float(r.get("targetRateTo") or v),
            "low": float(r.get("targetRateFrom") or v),
        })
    daily.sort(key=lambda p: p["date"])
    return daily


def _fred_dff_daily(start: str) -> list[dict[str, Any]]:
    points, _origin = fred_series_points("DFF", start)
    daily: list[dict[str, Any]] = []
    for day, raw_val in points:
        v = round(float(raw_val), 2)
        daily.append({"date": day, "value": v, "high": v, "low": v})
    if not daily:
        raise ValueError("FRED DFF had no observations")
    return daily


def fetch_fed_rate() -> dict[str, Any]:
    end = datetime.now(timezone.utc).date()
    start = (end - timedelta(days=800)).isoformat()
    fallback: str | None = None
    try:
        daily = _nyfed_effr_daily(start, end.isoformat())
        source = "Federal Reserve Bank of New York"
    except Exception:
        daily = _fred_dff_daily(start)
        source = "FRED DFF (EFFR, fallback)"
        fallback = "fred_dff"
    if len(daily) < 2:
        raise ValueError("EFFR history was too short")
    span_days = (
        datetime.strptime(daily[-1]["date"], "%Y-%m-%d").date()
        - datetime.strptime(daily[0]["date"], "%Y-%m-%d").date()
    ).days
    if span_days < 700:
        raise ValueError(f"EFFR history spans {span_days} days, wanted at least 2 years")

    history = _effr_chart_history(daily)
    latest = daily[-1]
    effr = float(latest["value"])
    target_low = latest["low"]
    target_high = latest["high"]
    prev_effr = float(daily[-2]["value"])
    change = effr - prev_effr
    change_pct = (change / prev_effr * 100.0) if prev_effr else 0.0
    vals = [p["value"] for p in daily]
    target_str = (
        f"{float(target_low):.2f}%–{float(target_high):.2f}%"
        if target_low is not None and target_high is not None
        else f"{effr:.2f}%"
    )

    metric: dict[str, Any] = {
        "key": "fed",
        "category": "rates",
        "symbol": "EFFR",
        "name_zh": "FED 聯邦基準利率",
        "name_en": "FED FUNDS RATE",
        "kanji": "利",
        "unit": "%",
        "decimals": 2,
        "color": "#ffb800",
        "value": round(effr, 2),
        "display_override": target_str,
        "sub_label": f"有效利率 EFFR {effr:.2f}%",
        "sub_label_en": f"Effective rate EFFR {effr:.2f}%",
        "target_low": float(target_low) if target_low is not None else effr,
        "target_high": float(target_high) if target_high is not None else effr,
        "prev_value": round(prev_effr, 2),
        "change": round(change, 2),
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest["date"],
        "source": source,
        "status": "ok",
        "chart_style": "step",
        "history": history,
    }
    if fallback:
        metric["fallback"] = fallback
    return metric


def fetch_aaii_sentiment() -> dict[str, Any]:
    """Fetch AAII Investor Sentiment Survey (Bullish%, Neutral%, Bearish%, Bull-Bear Spread)."""
    url = "https://www.aaii.com/sentimentsurvey/sent_results"
    html = _http_get(url, timeout=15).decode("utf-8", "ignore")
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I)

    now = datetime.now(timezone.utc)
    parsed: list[dict[str, Any]] = []
    cur_year = now.year
    prev_month = None

    for r in rows:
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S | re.I)
        ]
        if len(cells) < 4 or "%" not in cells[1]:
            continue
        dt_raw = cells[0]
        try:
            bull = float(cells[1].replace("%", "").strip())
            neut = float(cells[2].replace("%", "").strip())
            bear = float(cells[3].replace("%", "").strip())
        except ValueError:
            continue

        # Parse dates like "Dec 2" or "Dec 2, 2026"
        dt_obj = None
        for fmt in ("%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%m/%d/%Y"):
            try:
                dt_obj = datetime.strptime(dt_raw, fmt)
                break
            except ValueError:
                pass
        if dt_obj is None:
            try:
                tmp = datetime.strptime(dt_raw, "%b %d")
                if prev_month is not None and tmp.month > prev_month:
                    cur_year -= 1
                elif prev_month is None and tmp.month > now.month + 1:
                    cur_year -= 1
                prev_month = tmp.month
                dt_obj = tmp.replace(year=cur_year)
            except ValueError:
                continue

        spread = round(bull - bear, 1)
        parsed.append({
            "date": dt_obj.strftime("%Y-%m-%d"),
            "value": spread,
            "bullish": round(bull, 1),
            "neutral": round(neut, 1),
            "bearish": round(bear, 1),
            "high": round(bull, 1),
            "low": round(bear, 1),
        })

    if not parsed:
        raise ValueError("No AAII rows parsed")

    history = list(reversed(parsed))
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    change = round(latest["value"] - prev["value"], 1)
    vals = [p["value"] for p in history]
    sign = "+" if latest["value"] > 0 else ""

    return {
        "key": "aaii",
        "category": "sentiment",
        "symbol": "AAII",
        "name_zh": "AAII 散戶情緒調查",
        "name_en": "AAII BULL-BEAR SPREAD",
        "kanji": "散",
        "unit": "%",
        "decimals": 1,
        "color": "#00ff9d",
        "value": latest["value"],
        "display_override": f"{sign}{latest['value']:.1f}%",
        "sub_label": f"多 {latest['bullish']:.1f}% ｜ 空 {latest['bearish']:.1f}%",
        "sub_label_en": f"Bull {latest['bullish']:.1f}% | Bear {latest['bearish']:.1f}%",
        "bullish": latest["bullish"],
        "neutral": latest["neutral"],
        "bearish": latest["bearish"],
        "prev_value": prev["value"],
        "change": change,
        "change_pct": round(change, 1),  # percentage points change
        "delta_unit": "pp",
        "high_period": round(max(vals), 1),
        "low_period": round(min(vals), 1),
        "as_of": latest["date"],
        "source": "aaii.com/sentimentsurvey",
        "status": "ok",
        "history": history,
    }


def fetch_cboe_equity_pcr() -> dict[str, Any]:
    """Fetch daily CBOE Equity Put/Call Ratio for the last ~45 weekdays from CBOE CDN JSON."""
    today = datetime.now(timezone.utc).date()
    candidate_dates: list[str] = []
    d = today
    while len(candidate_dates) < 42:
        if d.weekday() < 5:
            candidate_dates.append(d.strftime("%Y-%m-%d"))
        d -= timedelta(days=1)

    def fetch_day(ds: str) -> tuple[str, float] | None:
        url = f"https://cdn.cboe.com/data/us/options/market_statistics/daily/{ds}_daily_options"
        try:
            raw = json.loads(_http_get(url, timeout=8).decode("utf-8"))
            for item in raw.get("ratios", []):
                if "EQUITY PUT/CALL RATIO" in str(item.get("name", "")).upper():
                    return (ds, round(float(item["value"]), 2))
        except Exception:
            return None
        return None

    points: list[tuple[str, float]] = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(fetch_day, candidate_dates):
            if res is not None:
                points.append(res)

    if not points:
        raise ValueError("No CBOE Equity P/C data fetched")

    points.sort(key=lambda x: x[0])
    history = [{"date": ds, "value": v, "high": v, "low": v} for ds, v in points]
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    change = round(latest["value"] - prev["value"], 2)
    change_pct = (change / prev["value"] * 100.0) if prev["value"] else 0.0
    vals = [p["value"] for p in history]

    return {
        "key": "cboe_pcr",
        "category": "sentiment",
        "symbol": "CPCE",
        "name_zh": "CBOE 權益賣權買權比",
        "name_en": "CBOE EQUITY PUT/CALL",
        "kanji": "權",
        "unit": "ratio",
        "decimals": 2,
        "color": "#ff4da6",
        "value": latest["value"],
        "prev_value": prev["value"],
        "change": change,
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest["date"],
        "source": "cboe.com/us/options/market_statistics",
        "status": "ok",
        "history": history,
    }


def _naaim_official_history() -> list[dict[str, Any]]:
    """Weekly rows from NAAIM's public table. Since 2026-08 the current print is paid;
    this table is the delayed public archive (it stopped at 2026-09-09 as of Dec 2026)."""
    url = "https://index.naaim.org/embeddable/table"
    html = _http_get(url, timeout=15, extra_headers={"Referer": "https://www.naaim.org/"}).decode("utf-8", "ignore")
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I)

    parsed: list[dict[str, Any]] = []
    for r in rows:
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S | re.I)
        ]
        if len(cells) < 2:
            continue
        try:
            dt_obj = datetime.strptime(cells[0], "%m/%d/%Y")
            val = float(cells[1].replace(",", ""))
        except ValueError:
            continue
        parsed.append({
            "date": dt_obj.strftime("%Y-%m-%d"),
            "value": round(val, 2),
            "high": round(val, 2),
            "low": round(val, 2),
        })
    if not parsed:
        raise ValueError("No NAAIM rows parsed")
    parsed.sort(key=lambda x: x["date"])
    return parsed[-52:]


def _naaim_stockcharts() -> dict[str, Any]:
    """Current weekly NAAIM print republished on StockCharts' free !NAAIM quote.

    Verified fields: quoteClose / perfSummaryQuote.endOfDay is the latest weekly
    reading; perfSummaryQuote.oneWeek is the prior week's reading.
    """
    url = (
        "https://stockcharts.com/json/data?cmd=get-symbol-data"
        "&symbols=%21NAAIM&optionalFields=symbolsummary&src=freecharts-symbol-summary"
    )
    raw = json.loads(_http_get(
        url,
        timeout=15,
        extra_headers={
            "Accept": "application/json",
            "Referer": "https://stockcharts.com/freecharts/symbolsummary.html?sym=!NAAIM",
        },
    ).decode("utf-8", "ignore"))
    symbols = raw.get("symbols") or []
    if not symbols:
        raise ValueError("StockCharts !NAAIM returned no symbols")
    sym = symbols[0]
    perf = sym.get("perfSummaryQuote") or {}
    end = perf.get("endOfDay") or {}
    week = perf.get("oneWeek") or {}
    price = end.get("price")
    if price is None:
        price = sym.get("quoteClose")
    if price is None:
        raise ValueError("StockCharts !NAAIM missing quote")
    value = float(price)
    if not -200.0 <= value <= 200.0:
        raise ValueError(f"StockCharts !NAAIM quote out of range: {value}")
    as_of = str(end.get("date") or "")[:10]
    if not as_of and sym.get("latestTrade"):
        as_of = datetime.strptime(str(sym["latestTrade"]), "%d %b %Y").strftime("%Y-%m-%d")
    if not as_of:
        raise ValueError("StockCharts !NAAIM missing as-of date")
    prev = float(week["price"]) if week.get("price") is not None else None
    prev_date = str(week.get("date") or "")[:10] or None
    if prev is not None and not -200.0 <= prev <= 200.0:
        prev, prev_date = None, None
    return {"value": value, "as_of": as_of, "prev": prev, "prev_date": prev_date}


def _naaim_metric(
    history: list[dict[str, Any]],
    *,
    source: str,
    status: str,
    sub_label: str,
    sub_label_en: str,
    prev_value: float | None = None,
) -> dict[str, Any]:
    latest = history[-1]
    if prev_value is None:
        prev_value = history[-2]["value"] if len(history) >= 2 else latest["value"]
    change = round(latest["value"] - prev_value, 2)
    change_pct = (change / abs(prev_value) * 100.0) if prev_value else 0.0
    vals = [p["value"] for p in history]
    return {
        "key": "naaim",
        "category": "sentiment",
        "symbol": "NAAIM",
        "name_zh": "NAAIM 主動部位指數",
        "name_en": "NAAIM EXPOSURE INDEX",
        "kanji": "倉",
        "unit": "%",
        "decimals": 2,
        "color": "#38bdf8",
        "value": latest["value"],
        "sub_label": sub_label,
        "sub_label_en": sub_label_en,
        "prev_value": round(prev_value, 2),
        "change": change,
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest["date"],
        "source": source,
        "status": status,
        "history": history,
    }


def fetch_naaim_exposure() -> dict[str, Any]:
    """Current weekly NAAIM from StockCharts !NAAIM, with the official table as history.

    NAAIM moved the live index behind a subscription on 2026-08-01. The public
    naaim.org table is a ~3 month delay and was still stuck at 2026-09-09 when
    checked on 2026-12-06. StockCharts republishes the latest weekly close for
    free. If that quote is missing, fall back to the official table and mark it
    stale instead of failing the build.
    """
    table_hist: list[dict[str, Any]] = []
    try:
        table_hist = _naaim_official_history()
    except Exception:
        table_hist = []

    live = None
    try:
        live = _naaim_stockcharts()
    except Exception:
        live = None

    history_map: dict[str, dict[str, Any]] = {p["date"]: dict(p) for p in table_hist}
    if live is not None:
        if live["prev"] is not None and live["prev_date"]:
            prev_v = round(float(live["prev"]), 2)
            history_map[live["prev_date"]] = {
                "date": live["prev_date"], "value": prev_v, "high": prev_v, "low": prev_v,
            }
        cur_v = round(float(live["value"]), 2)
        history_map[live["as_of"]] = {
            "date": live["as_of"], "value": cur_v, "high": cur_v, "low": cur_v,
        }
        history = [history_map[k] for k in sorted(history_map)][-52:]
        as_of_dt = datetime.strptime(live["as_of"], "%Y-%m-%d").date()
        age_days = (datetime.now(timezone.utc).date() - as_of_dt).days
        stale = age_days > 12
        prev_txt = f"{float(live['prev']):.2f}" if live["prev"] is not None else "--"
        if stale:
            sub = f"停更 · StockCharts 停在 {live['as_of']} · 官方指數已改付費"
            sub_en = f"Stale · StockCharts frozen at {live['as_of']} · official index is paid"
            status = "stale"
        else:
            sub = f"週值 · 前週 {prev_txt}"
            sub_en = f"Weekly · prior week {prev_txt}"
            status = "ok"
        return _naaim_metric(
            history,
            source="StockCharts (!NAAIM)",
            status=status,
            sub_label=sub,
            sub_label_en=sub_en,
            prev_value=float(live["prev"]) if live["prev"] is not None else None,
        )

    if not history_map:
        raise ValueError("NAAIM unavailable from StockCharts and the official public table")
    history = [history_map[k] for k in sorted(history_map)][-52:]
    latest_date = history[-1]["date"]
    metric = _naaim_metric(
        history,
        source="naaim.org (Public Feed, delayed fallback)",
        status="stale",
        sub_label=f"停更 · 官方公開表停在 {latest_date}（2026-09 起改付費）",
        sub_label_en=f"Stale · public table frozen at {latest_date} (paid since Sep 2026)",
    )
    metric["fallback"] = "naaim_public_archive"
    return metric


def fetch_finra_margin_debt() -> dict[str, Any]:
    """Fetch FINRA Monthly Margin Debt (Latest Value in $B, YoY%, MoM direction & $B)."""
    url = "https://www.thetrading.tools/data/indicators/margin-debt.csv"
    txt = _http_get(url, timeout=15).decode("utf-8", "ignore")
    reader = csv.DictReader(io.StringIO(txt))

    rows: list[dict[str, Any]] = []
    for row in reader:
        try:
            dt = row["date"].strip()
            debit_m = float(row["debit_balances"])  # USD millions
            debit_b = round(debit_m / 1000.0, 2)    # USD billions
            yoy = float(row["debit_yoy"]) if row.get("debit_yoy") else 0.0
            mom_m = float(row["debit_mom"]) if row.get("debit_mom") else 0.0
            rows.append({
                "date": dt,
                "value": debit_b,
                "yoy": round(yoy, 2),
                "mom_b": round(mom_m / 1000.0, 2),
                "high": debit_b,
                "low": debit_b,
            })
        except Exception:
            continue

    if not rows:
        raise ValueError("No FINRA margin debt rows parsed")

    history = rows[-36:]  # last 36 months
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    mom_b = round(latest["value"] - prev["value"], 2)
    mom_pct = round((mom_b / prev["value"]) * 100.0, 2) if prev["value"] else 0.0
    mom_dir = "月增" if mom_b >= 0 else "月減"
    mom_dir_en = "MoM up" if mom_b >= 0 else "MoM down"
    yoy_sign = "+" if latest["yoy"] >= 0 else ""
    vals = [p["value"] for p in history]

    return {
        "key": "margin_debt",
        "category": "sentiment",
        "symbol": "FINRA",
        "name_zh": "FINRA 保證金負債",
        "name_en": "FINRA MARGIN DEBT",
        "kanji": "槓",
        "unit": "B USD",
        "decimals": 1,
        "color": "#ff9e00",
        "value": round(latest["value"], 1),
        "display_override": f"${latest['value']:,.1f}B",
        "sub_label": f"YoY {yoy_sign}{latest['yoy']:.1f}% ｜ {mom_dir} {mom_pct:+.1f}%",
        "sub_label_en": f"YoY {yoy_sign}{latest['yoy']:.1f}% | {mom_dir_en} {mom_pct:+.1f}%",
        "yoy_pct": latest["yoy"],
        "mom_pct": mom_pct,
        "prev_value": round(prev["value"], 1),
        "change": round(mom_b, 1),
        "change_pct": mom_pct,
        "high_period": round(max(vals), 1),
        "low_period": round(min(vals), 1),
        "as_of": latest["date"][:7],
        "source": "FINRA Margin Statistics",
        "status": "ok",
        "history": history,
    }


_INSIDER_TITLE_RE = re.compile(
    r"USA Overall Market:\s*([0-9]+\.[0-9]+)\s*\(([A-Za-z]{3,9}\s+\d{4})\)"
)
# GuruFocus USA overall ratio. The long-run average on the card is 0.39.
# A headline more than triple the stored print is a stale or misread snippet.
_INSIDER_MIN = 0.05
_INSIDER_MAX = 2.50
_INSIDER_MAX_MULTIPLE = 3.0


def _shift_month_start(day: date, months: int) -> date:
    index = day.month - 1 + months
    year = day.year + index // 12
    month = index % 12 + 1
    return date(year, month, 1)


def _parse_insider_headline(title: str) -> tuple[str, float] | None:
    match = _INSIDER_TITLE_RE.search(title or "")
    if not match:
        return None
    try:
        value = round(float(match.group(1)), 2)
    except ValueError:
        return None
    for fmt in ("%b %Y", "%B %Y"):
        try:
            month = datetime.strptime(match.group(2), fmt).strftime("%Y-%m-01")
        except ValueError:
            continue
        return month, value
    return None


def _insider_headline_ok(
    month: str,
    value: float,
    history_map: dict[str, dict[str, Any]],
    today: date,
) -> bool:
    """Reject a stale month, a future month, or a jump no headline should apply."""
    if not _INSIDER_MIN <= value <= _INSIDER_MAX:
        return False
    try:
        point = date.fromisoformat(month)
    except ValueError:
        return False
    if point > _shift_month_start(date(today.year, today.month, 1), 1):
        return False
    if not history_map:
        return True
    latest = max(history_map)
    if month < latest:
        return False
    try:
        anchor = float(history_map[latest]["value"])
    except (KeyError, TypeError, ValueError):
        return True
    if anchor <= 0:
        return True
    ratio = value / anchor
    if (ratio > _INSIDER_MAX_MULTIPLE or ratio < 1.0 / _INSIDER_MAX_MULTIPLE) and abs(value - anchor) > 0.25:
        return False
    return True


def _select_insider_headline(
    titles: list[str],
    history_map: dict[str, dict[str, Any]],
    today: date,
) -> tuple[str, float] | None:
    """Latest plausible GuruFocus month in the feed, not the first title."""
    best: tuple[str, float] | None = None
    for title in titles:
        parsed = _parse_insider_headline(title)
        if parsed is None:
            continue
        month, value = parsed
        if not _insider_headline_ok(month, value, history_map, today):
            continue
        if best is None or month > best[0]:
            best = (month, value)
    return best


def fetch_insider_ratio(prev_cached: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch GuruFocus USA Overall Market Insider Buy/Sell Ratio via Google News RSS.

    The month in the headline is the series period. An older month listed first,
    or a number more than triple the stored print, does not overwrite history.
    """
    rss_url = (
        "https://news.google.com/rss/search?"
        "q=%22Insider+Buy%2FSell+Ratio+-+USA+Overall+Market%22+GuruFocus&hl=en-US&gl=US&ceid=US:en"
    )
    xml = _http_get(rss_url, timeout=12).decode("utf-8", "ignore")
    titles = [html_lib.unescape(t) for t in re.findall(r"<title>(.*?)</title>", xml)[1:]]

    # Baseline verified GuruFocus USA Overall Market monthly series (long-term avg 0.39, median 0.34)
    seed_history = [
        {"date": "2025-12-01", "value": 0.29, "high": 0.29, "low": 0.29},
        {"date": "2026-03-01", "value": 0.36, "high": 0.36, "low": 0.36},
        {"date": "2026-06-01", "value": 0.33, "high": 0.33, "low": 0.33},
        {"date": "2026-09-01", "value": 0.41, "high": 0.41, "low": 0.41},
        {"date": "2026-11-01", "value": 0.46, "high": 0.46, "low": 0.46},
        {"date": "2026-12-01", "value": 0.51, "high": 0.51, "low": 0.51},
    ]

    history_map: dict[str, dict[str, Any]] = {p["date"]: dict(p) for p in seed_history}
    if prev_cached and isinstance(prev_cached.get("history"), list):
        for p in prev_cached["history"]:
            if p.get("date") and p.get("value") is not None:
                history_map[p["date"]] = p

    picked = _select_insider_headline(titles, history_map, datetime.now(timezone.utc).date())
    if picked is not None:
        as_of_str, val = picked
        history_map[as_of_str] = {
            "date": as_of_str,
            "value": round(val, 2),
            "high": round(val, 2),
            "low": round(val, 2),
        }

    history = [history_map[k] for k in sorted(history_map.keys())]
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    change = round(latest["value"] - prev["value"], 2)
    change_pct = round((change / prev["value"]) * 100.0, 2) if prev["value"] else 0.0
    vals = [p["value"] for p in history]

    return {
        "key": "insider_ratio",
        "category": "sentiment",
        "symbol": "INSIDER",
        "name_zh": "內部人買賣比 (美股)",
        "name_en": "INSIDER BUY/SELL RATIO",
        "kanji": "內",
        "unit": "ratio",
        "decimals": 2,
        "color": "#a3e635",
        "value": latest["value"],
        "sub_label": "長期均值 0.39 ｜ 中位數 0.34",
        "sub_label_en": "Long-run avg 0.39 | median 0.34",
        "prev_value": prev["value"],
        "change": change,
        "change_pct": change_pct,
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest["date"][:7],
        "source": "GuruFocus (USA Overall Market)",
        "status": "ok",
        "history": history,
    }


_BOFA_SEED_HISTORY = [
    {"date": "2026-05-26", "value": 8.0, "high": 8.0, "low": 8.0},
    {"date": "2026-08-14", "value": 8.3, "high": 8.3, "low": 8.3},
    {"date": "2026-09-18", "value": 8.2, "high": 8.2, "low": 8.2},
    {"date": "2026-10-08", "value": 8.1, "high": 8.1, "low": 8.1},
    {"date": "2026-10-15", "value": 7.4, "high": 7.4, "low": 7.4},
    {"date": "2026-11-20", "value": 7.1, "high": 7.1, "low": 7.1},
]

# One decimal on the 0–10 gauge. Percentages ("9.4%") are not readings.
# A following period is end of sentence, not another decimal place.
_BOFA_NUM = r"(?<![\d.])((?:10\.0|[0-9]\.[0-9]))(?!\d|\s*(?:%|percent\b|pct\b))"
_BOFA_FROM_TO_RE = re.compile(rf"\bfrom\s+{_BOFA_NUM}\s+to\s+{_BOFA_NUM}\b", re.I)
_BOFA_TO_FROM_RE = re.compile(rf"\bto\s+{_BOFA_NUM}\s+from\s+{_BOFA_NUM}\b", re.I)
_BOFA_VAL_RE = re.compile(
    rf"(?:fell|slipped|dropped|slid|slides|rose|rises|climbed|jumped|edged|ticked|"
    rf"moved|rebounded|surged|sank|dipped|retreated|eased|declined|increased|"
    rf"stands?|stood|sits?|sat|remained|held|hit|hits|reached|at|to|:)\s+"
    rf"(?:to\s+)?{_BOFA_NUM}\b",
    re.I,
)
_BOFA_STATED_RE = re.compile(
    rf"\b(?:is|was|reads)\s+(?:a\s+)?(?:neutral\s+|extreme\s+)?{_BOFA_NUM}\b",
    re.I,
)
_BOFA_NAME_RE = re.compile(r"Bull\s*(?:&|and|-)\s*Bear\s*(?:Indicator|Gauge)", re.I)
_BOFA_PAST_PHRASE = re.compile(
    r"\b(?:earlier|previously|last\s+year|months?\s+ago|weeks?\s+ago|years?\s+ago|"
    r"at\s+the\s+time|had\s+(?:hit|reached)|once\s+(?:hit|reached))\b",
    re.I,
)
_BOFA_MONTHS = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


def _bofa_published_parts(published: str | None) -> tuple[int | None, int | None]:
    if not published or len(published) < 7:
        return None, None
    try:
        return int(published[:4]), int(published[5:7])
    except ValueError:
        return None, None


def _bofa_number_is_historical(window: str, start: int, end: int, published: str | None) -> bool:
    """True when the number is a past print, not the article's current reading.

    On 2026-12-19 a Bing snippet's first number was the January 9.4 ("climbed
    to 9.4 in January") and the parser dated that to the article day.
    """
    before = window[max(0, start - 20) : start]
    after = window[end : end + 20]
    local = f"{before}{window[start:end]}{after}"
    if _BOFA_PAST_PHRASE.search(local):
        return True
    pub_year, pub_month = _bofa_published_parts(published)
    for year_text in re.findall(r"\b(?:19|20)\d{2}\b", local):
        year = int(year_text)
        if pub_year is None or year != pub_year:
            return True
    low = local.lower()
    months: set[int] = set()
    for name, month in _BOFA_MONTHS.items():
        if re.search(rf"\b{name}\b", low):
            months.add(month)
    if re.search(r"\bmay\b(?=\s+\d)", low):
        months.add(5)
    for month in months:
        if pub_month is None or month != pub_month:
            return True
    return False


def _bofa_window_candidates(window: str, published: str | None) -> list[tuple[int, float]]:
    """Current-reading candidates in one post-name window, earliest first."""
    occupied = [False] * (len(window) + 1)
    found: list[tuple[int, float]] = []

    def occupy(start: int, end: int) -> None:
        for index in range(max(0, start), min(len(occupied), end)):
            occupied[index] = True

    def blocked(start: int, end: int) -> bool:
        return any(occupied[index] for index in range(max(0, start), min(len(occupied), end)))

    def consider(start: int, end: int, raw: str, *, historical_span: tuple[int, int] | None = None) -> None:
        try:
            value = round(float(raw), 1)
        except ValueError:
            return
        if not 0.0 <= value <= 10.0:
            occupy(start, end)
            return
        span = historical_span or (start, end)
        if _bofa_number_is_historical(window, span[0], span[1], published):
            occupy(start, end)
            return
        found.append((start, value))
        occupy(start, end)

    for match in _BOFA_FROM_TO_RE.finditer(window):
        # "fell from 6.0 to 5.6" — the destination is the current print,
        # unless the whole phrase is about a past month ("from 9.4 to 9.7 in August").
        consider(match.start(2), match.end(2), match.group(2), historical_span=(match.start(2), match.end(2)))
        occupy(match.start(), match.end())
    for match in _BOFA_TO_FROM_RE.finditer(window):
        if blocked(match.start(), match.end()):
            continue
        consider(match.start(1), match.end(1), match.group(1))
        occupy(match.start(), match.end())
    for regex in (_BOFA_VAL_RE, _BOFA_STATED_RE):
        for match in regex.finditer(window):
            if blocked(match.start(1), match.end(1)):
                continue
            consider(match.start(1), match.end(1), match.group(1))
    found.sort(key=lambda item: item[0])
    return found


def _extract_bofa_reading(text: str, published: str | None = None) -> float | None:
    """Current 0.0–10.0 Bull & Bear reading, skipping historical mentions.

    The first number after the name is not enough. A Dec 2026 recap can lead
    with "climbed to 9.4 in January" and only then give this week's 5.6.
    ``published`` is the article day (YYYY-MM-DD); a month or year other than
    that one marks the number as history.
    """
    clean = re.sub(r"<[^>]+>", " ", html_lib.unescape(text or ""))
    clean = re.sub(r"\s+", " ", clean)
    for match in _BOFA_NAME_RE.finditer(clean):
        window = clean[match.end() : match.end() + 280]
        found = _bofa_window_candidates(window, published)
        if found:
            return found[0][1]
    return None


def _parse_rss_pubdate(raw_date: str) -> str | None:
    try:
        pub_dt = email.utils.parsedate_to_datetime(raw_date.strip())
    except (TypeError, ValueError):
        return None
    return pub_dt.strftime("%Y-%m-%d")


def _remember_bofa_reading(readings: dict[str, float], ds: str, reading: float | None) -> None:
    """Keep the first parsed print for a day. RSS lists the newest item first."""
    if reading is None or ds in readings:
        return
    readings[ds] = reading


def _bofa_google_news_readings() -> dict[str, float]:
    """Primary feed: Google News RSS search for BofA Bull & Bear Indicator."""
    rss_url = (
        "https://news.google.com/rss/search?"
        "q=%22BofA%22+%22Bull+%26+Bear+Indicator%22+OR+%22Bull+and+Bear+Indicator%22&hl=en-US&gl=US&ceid=US:en"
    )
    xml = _http_get(rss_url, timeout=12).decode("utf-8", "ignore")
    items = re.findall(r"<item>(.*?)</item>", xml, re.S)
    readings: dict[str, float] = {}
    for item in items[:20]:
        t_m = re.search(r"<title>(.*?)</title>", item, re.S)
        d_m = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        desc_m = re.search(r"<description>(.*?)</description>", item, re.S)
        if not t_m or not d_m:
            continue
        ds = _parse_rss_pubdate(d_m.group(1))
        if not ds or ds < "2026-10-01":
            continue
        blob = t_m.group(1) + " " + (desc_m.group(1) if desc_m else "")
        _remember_bofa_reading(readings, ds, _extract_bofa_reading(blob, published=ds))
    return readings


def _bofa_bing_news_readings() -> dict[str, float]:
    """Secondary feed: Bing News RSS snippets plus article body extraction."""
    rss_url = (
        "https://www.bing.com/news/search?"
        "q=%22Bull+%26+Bear+Indicator%22+BofA&qft=interval%3d%228%22&format=rss"
    )
    xml = _http_get(rss_url, timeout=12).decode("utf-8", "ignore")
    items = re.findall(r"<item>(.*?)</item>", xml, re.S)
    readings: dict[str, float] = {}
    article_candidates: list[tuple[str, str]] = []
    for item in items[:12]:
        t_m = re.search(r"<title>(.*?)</title>", item, re.S)
        d_m = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        desc_m = re.search(r"<description>(.*?)</description>", item, re.S)
        l_m = re.search(r"<link>(.*?)</link>", item, re.S)
        if not d_m:
            continue
        ds = _parse_rss_pubdate(d_m.group(1))
        if not ds or ds < "2026-10-01":
            continue
        blob = (t_m.group(1) if t_m else "") + " " + (desc_m.group(1) if desc_m else "")
        reading = _extract_bofa_reading(blob, published=ds)
        if reading is not None:
            _remember_bofa_reading(readings, ds, reading)
            continue
        if ds in readings or not l_m:
            continue
        raw_link = html_lib.unescape(l_m.group(1).strip())
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_link).query)
        target = (qs.get("url") or [""])[0]
        if target.startswith("http"):
            article_candidates.append((ds, target))

    article_candidates.sort(key=lambda pair: pair[0], reverse=True)
    fetched_articles = 0
    for ds, target in article_candidates:
        if ds in readings or fetched_articles >= 4:
            continue
        fetched_articles += 1
        try:
            body = _http_get(target, timeout=8, retries=1).decode("utf-8", "ignore")
        except Exception:
            continue
        _remember_bofa_reading(readings, ds, _extract_bofa_reading(body, published=ds))
    return readings


def _apply_bofa_reading(history_map: dict[str, dict[str, Any]], ds: str, reading: float) -> str:
    """Merge one news reading. Returns accepted, confirmed, echo, or rejected.

    A new reading is not allowed to delete an older accepted point. Same-week
    echoes stay on the earlier date. Moves above ``BOFA_MAX_STEP`` are ignored.
    """
    try:
        new_day = date.fromisoformat(ds)
        value = round(float(reading), 1)
    except (TypeError, ValueError):
        return "rejected"
    if not 0.0 <= value <= 10.0:
        return "rejected"
    baseline = sanitize_bofa_history(list(history_map.values()))
    baseline_values = {point["date"]: float(point["value"]) for point in baseline}
    trial = [dict(point) for point in baseline]
    trial.append({"date": ds, "value": value, "high": value, "low": value})
    cleaned = sanitize_bofa_history(trial)
    cleaned_values = {point["date"]: float(point["value"]) for point in cleaned}
    if any(existing not in cleaned_values for existing in baseline_values):
        return "rejected"
    if cleaned_values != baseline_values:
        history_map.clear()
        for point in cleaned:
            history_map[point["date"]] = point
    if ds in cleaned_values and ds not in baseline_values:
        return "accepted"
    if ds in baseline_values:
        if bofa_step_delta(baseline_values[ds], value) <= BOFA_REVISION_TOLERANCE:
            return "confirmed"
        return "rejected"
    prev_dates = [existing for existing in baseline_values if existing < ds]
    if prev_dates:
        prev_ds = max(prev_dates)
        gap = (new_day - date.fromisoformat(prev_ds)).days
        delta = bofa_step_delta(baseline_values[prev_ds], value)
        if gap < BOFA_MIN_NEW_PRINT_DAYS and delta <= BOFA_REVISION_TOLERANCE:
            return "echo"
        if gap < BOFA_MIN_NEW_PRINT_DAYS or delta > BOFA_MAX_STEP:
            return "rejected"
    return "rejected"


def fetch_bofa_bull_bear(prev_cached: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch latest BofA Bull & Bear Indicator via Google News RSS + Bing News RSS.

    Never swallows all source failures and never serves seed-only history as fresh.
    A news number that fails the weekly sanity check does not replace the last
    valid print. Cached history is sanitized first, so a stored 2026-12-19
    reading of 9.4 is dropped and the series returns to 5.6.
    """
    source_errors: list[str] = []
    google_readings: dict[str, float] = {}
    bing_readings: dict[str, float] = {}

    try:
        google_readings = _bofa_google_news_readings()
    except Exception as exc:
        source_errors.append(f"Google News RSS: {exc}")

    try:
        bing_readings = _bofa_bing_news_readings()
    except Exception as exc:
        source_errors.append(f"Bing News RSS: {exc}")

    if len(source_errors) == 2:
        raise RuntimeError(f"BofA Bull & Bear sources failed ({'; '.join(source_errors)})")

    history_map: dict[str, dict[str, Any]] = {p["date"]: dict(p) for p in _BOFA_SEED_HISTORY}
    cached_dates: set[str] = set()
    if prev_cached and isinstance(prev_cached.get("history"), list):
        for point in prev_cached["history"]:
            if isinstance(point, dict) and point.get("date") and point.get("value") is not None:
                ds = str(point["date"])[:10]
                history_map[ds] = dict(point)
                cached_dates.add(ds)
    history_map = {point["date"]: point for point in sanitize_bofa_history(list(history_map.values()))}

    accepted_google: set[str] = set()
    accepted_bing: set[str] = set()
    for ds, reading in google_readings.items():
        outcome = _apply_bofa_reading(history_map, ds, reading)
        if outcome in {"accepted", "confirmed"}:
            accepted_google.add(ds)
    for ds, reading in bing_readings.items():
        if ds in accepted_google:
            continue
        if (
            ds in google_readings
            and ds not in accepted_google
            and bofa_step_delta(google_readings[ds], reading) == 0
        ):
            continue
        outcome = _apply_bofa_reading(history_map, ds, reading)
        if outcome in {"accepted", "confirmed"}:
            accepted_bing.add(ds)

    history = [history_map[k] for k in sorted(history_map)]
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    change = round(latest["value"] - prev["value"], 1)
    change_pct = round((change / prev["value"]) * 100.0, 2) if prev["value"] else 0.0
    vals = [p["value"] for p in history]

    prev_trusted = bool(
        prev_cached
        and prev_cached.get("fallback") != "seed"
        and str(prev_cached.get("status") or "") != "error"
        and latest["date"] in cached_dates
    )
    is_seed_only = (
        latest["date"] not in accepted_google
        and latest["date"] not in accepted_bing
        and not prev_trusted
    )

    try:
        age_days = (datetime.now(timezone.utc).date() - date.fromisoformat(latest["date"])).days
    except ValueError:
        age_days = 99
    is_stale = is_seed_only or age_days > 8

    fallback: str | None = None
    if is_seed_only:
        source = "BofA Flow Show (seed fallback — no live match)"
        fallback = "seed"
    elif latest["date"] in accepted_bing and latest["date"] not in accepted_google:
        source = "BofA Global Research (Flow Show, Bing News fallback)"
        fallback = "bing_news"
    else:
        source = "BofA Global Research (Flow Show)"

    if latest["value"] >= 8.0:
        zone = "極度貪婪 · 賣出訊號 (≥8.0)"
        zone_en = "Extreme greed · sell signal (≥8.0)"
    elif latest["value"] <= 2.0:
        zone = "極度恐慌 · 買進訊號 (≤2.0)"
        zone_en = "Extreme fear · buy signal (≤2.0)"
    elif latest["value"] >= 6.0:
        zone = "中性偏熱 (賣出門檻 8.0)"
        zone_en = "Warm (sell threshold 8.0)"
    else:
        zone = "中性區間 (2.0 – 8.0)"
        zone_en = "Neutral (2.0 – 8.0)"

    metric: dict[str, Any] = {
        "key": "bofa_bb",
        "category": "sentiment",
        "symbol": "BOFA-BB",
        "name_zh": "美銀牛熊指標",
        "name_en": "BOFA BULL & BEAR",
        "kanji": "熊",
        "unit": "/ 10",
        "decimals": 1,
        "color": "#f43f5e",
        "value": latest["value"],
        "sub_label": zone,
        "sub_label_en": zone_en,
        "prev_value": prev["value"],
        "change": change,
        "change_pct": change_pct,
        "high_period": round(max(vals), 1),
        "low_period": round(min(vals), 1),
        "as_of": latest["date"],
        "source": source,
        "status": "stale" if is_stale else "ok",
        "history": history,
    }
    if fallback:
        metric["fallback"] = fallback
    return metric


_MONTH_CODE = "FGHJKMNQUVXZ"
_MONTH_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# Second day of each meeting, when the rate decision is announced.
# 2027-10-26/27 is a strategy meeting with no policy decision, so it is omitted.
_FOMC_DECISION_DATES = (
    # Second day of each meeting, when the rate decision is announced.
    # The new rate takes effect the following day. 2025-08-22 was a notation
    # vote, not a policy meeting. 2027-10-26/27 is a strategy meeting.
    "2024-12-18",
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
    "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-11-17",
)


def _treasury_2y_year(year: int) -> list[tuple[str, float]]:
    # `/all/all` returns HTTP 400. The year-scoped CSV is the one that answers.
    url = (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
        f"&field_tdr_date_value={year}&page&_format=csv"
    )
    text = _http_get(url, timeout=20).decode("utf-8-sig", "ignore")
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 2:
        raise ValueError(f"Treasury yield CSV {year} was empty")
    header = [h.strip() for h in rows[0]]
    try:
        idx = header.index("2 Yr")
    except ValueError as exc:
        raise ValueError(f"Treasury CSV {year} has no 2 Yr column") from exc
    points: list[tuple[str, float]] = []
    for row in rows[1:]:
        if len(row) <= idx:
            continue
        raw_dt = row[0].strip()
        raw_val = row[idx].strip()
        if not raw_dt or not raw_val or raw_val in {"N/A", "."}:
            continue
        try:
            dt = datetime.strptime(raw_dt, "%m/%d/%Y").strftime("%Y-%m-%d")
            val = float(raw_val)
        except ValueError:
            continue
        points.append((dt, val))
    if not points:
        raise ValueError(f"Treasury CSV {year} had no 2Y observations")
    return points


def _yield_metric(
    points: list[tuple[str, float]],
    *,
    symbol: str,
    source: str,
) -> dict[str, Any]:
    merged: dict[str, float] = {}
    for dt, val in points:
        merged[dt] = val
    ordered = sorted(merged)
    history = []
    for dt in ordered[-180:]:
        v = round(merged[dt], 3)
        history.append({"date": dt, "value": v, "high": v, "low": v})
    if not history:
        raise ValueError("No 2Y observations")
    current = history[-1]["value"]
    prev = history[-2]["value"] if len(history) >= 2 else current
    change = current - prev
    change_pct = (change / prev * 100.0) if prev else 0.0
    vals = [p["value"] for p in history]
    return {
        "key": "us2y",
        "category": "rates",
        "symbol": symbol,
        "name_zh": "美國 2Y 國債收益率",
        "name_en": "US 2Y TREASURY YIELD",
        "kanji": "二",
        "unit": "%",
        "decimals": 2,
        "color": "#2dd4bf",
        "value": round(current, 2),
        "prev_value": round(prev, 2),
        "change": round(change, 2),
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": history[-1]["date"],
        "source": source,
        "status": "ok",
        "history": history,
    }


def _fred_dgs2_points() -> list[tuple[str, float]]:
    start = (datetime.now(timezone.utc).date() - timedelta(days=400)).isoformat()
    points, _origin = fred_series_points("DGS2", start)
    if not points:
        raise ValueError("FRED DGS2 had no observations")
    return points


def _cnbc_us2y_closes() -> list[tuple[str, float]]:
    """On-the-run 2-year yield closes from CNBC/Tradeweb.

    The Treasury par curve and FRED DGS2 can lag a session. On 2026-12-07 both
    still ended on 2026-12-03 while this daily bar for 2026-12-04 was already
    4.806. The stamp's first eight digits are the New York session date.
    """
    today = datetime.now(timezone.utc).date()
    start = (today - timedelta(days=45)).strftime("%Y%m%d")
    end = (today + timedelta(days=2)).strftime("%Y%m%d")
    url = (
        "https://ts-api.cnbc.com/harmony/app/bars/US2Y/1D/"
        f"{start}000000/{end}235959/adjusted/GMT.json"
    )
    raw = json.loads(_http_get(url, timeout=15).decode("utf-8", "ignore"))
    bars = ((raw.get("barData") or {}).get("priceBars")) or []
    out: list[tuple[str, float]] = []
    for bar in bars:
        stamp = str(bar.get("tradeTime") or "")
        if len(stamp) < 8 or bar.get("close") in (None, ""):
            continue
        try:
            day = datetime.strptime(stamp[:8], "%Y%m%d").date().isoformat()
            close = float(bar["close"])
        except ValueError:
            continue
        out.append((day, close))
    if not out:
        raise ValueError("CNBC US2Y returned no closes")
    return out


def _fill_missing_closes(
    points: list[tuple[str, float]],
    extra: list[tuple[str, float]],
    through: str,
) -> tuple[list[tuple[str, float]], list[str]]:
    """Keep every official close. Append later trading-day closes up to ``through``."""
    latest = max((day for day, _ in points), default="")
    by_day: dict[str, float] = {}
    for day, close in extra:
        by_day[day] = close
    merged = list(points)
    seen = {day for day, _ in points}
    filled: list[str] = []
    for day in sorted(by_day):
        if day <= latest or day > through or day in seen:
            continue
        try:
            session = date.fromisoformat(day)
        except ValueError:
            continue
        if not is_trading_day(session):
            continue
        close = by_day[day]
        if not 0.0 < close < 25.0:
            continue
        merged.append((day, close))
        seen.add(day)
        filled.append(day)
    return merged, filled


def fetch_us_2y() -> dict[str, Any]:
    """Daily close of the US 2-year yield.

    Treasury's par curve is the series. When that file (and FRED) stop short of
    the last session that should already be closed, the missing sessions are
    the CNBC/Tradeweb on-the-run closes. Official rows are not replaced.
    """
    now = datetime.now(timezone.utc)
    points: list[tuple[str, float]] = []
    errors: list[str] = []
    source = "U.S. Treasury Daily Yield Curve"
    symbol = "US2Y"
    fallback: str | None = None
    for year in (now.year, now.year - 1):
        try:
            points.extend(_treasury_2y_year(year))
        except Exception as exc:
            errors.append(f"{year}: {exc}")
    if not points:
        try:
            points = _fred_dgs2_points()
            source = "FRED DGS2 (H.15, fallback)"
            symbol = "DGS2"
            fallback = "fred_dgs2"
        except Exception as exc:
            errors.append(f"FRED: {exc}")
    through = last_published_trading_day(now).isoformat()
    filled: list[str] = []
    try:
        extra = _cnbc_us2y_closes()
        if not points:
            points = [
                (day, close)
                for day, close in extra
                if day <= through and is_trading_day(date.fromisoformat(day)) and 0.0 < close < 25.0
            ]
            source = "CNBC US2Y (Tradeweb, fallback)"
            symbol = "US2Y"
            fallback = "cnbc_us2y"
        else:
            points, filled = _fill_missing_closes(points, extra, through)
    except Exception as exc:
        errors.append(f"CNBC: {exc}")
    if not points:
        detail = "; ".join(errors) if errors else "no rows"
        raise ValueError(f"US 2Y unavailable ({detail})")
    if filled:
        source = f"{source} + CNBC US2Y fallback for {', '.join(filled)} (official curve had not posted)"
        fallback = f"{fallback}+cnbc_us2y" if fallback else "cnbc_us2y_gap_fill"
    metric = _yield_metric(points, symbol=symbol, source=source)
    if fallback:
        metric["fallback"] = fallback
    return metric


def _yahoo_daily_bars(symbol: str, range_str: str = "6mo") -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    encoded = urllib.parse.quote(symbol, safe="")
    raw, host = _yahoo_get_json(
        f"/v8/finance/chart/{encoded}?range={range_str}&interval=1d",
        timeout=15,
    )
    result = (raw.get("chart") or {}).get("result") or []
    if not result:
        err = (raw.get("chart") or {}).get("error")
        raise ValueError(f"No Yahoo bars for {symbol}: {err}")
    meta = result[0].get("meta") or {}
    timestamps = result[0].get("timestamp") or []
    quote = ((result[0].get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    volumes = quote.get("volume") or []
    bars: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, ts in enumerate(timestamps):
        close = closes[i] if i < len(closes) else None
        if close is None:
            continue
        dt_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        high = highs[i] if i < len(highs) and highs[i] is not None else close
        low = lows[i] if i < len(lows) and lows[i] is not None else close
        volume = volumes[i] if i < len(volumes) and volumes[i] is not None else None
        bar = {
            "date": dt_str,
            "close": float(close),
            "high": float(high),
            "low": float(low),
            "volume": volume,
        }
        if dt_str in seen and bars:
            bars[-1] = bar
        else:
            seen.add(dt_str)
            bars.append(bar)
    if not bars:
        raise ValueError(f"Empty Yahoo history for {symbol}")
    live = meta.get("regularMarketPrice")
    if live is not None and bars:
        day = bars[-1]["date"]
        if meta.get("regularMarketTime"):
            day = et_day_from_unix(meta["regularMarketTime"])
        price = float(live)
        if day == bars[-1]["date"]:
            bars[-1]["close"] = price
        elif day > bars[-1]["date"]:
            bars.append({
                "date": day,
                "close": price,
                "high": price,
                "low": price,
                "volume": meta.get("regularMarketVolume"),
            })
    return meta, bars, host


def fetch_futures_curve(
    root: str,
    venue: str,
    key: str,
    name_zh: str,
    name_en: str,
    kanji: str,
    color: str,
    source: str,
    months: int = 8,
    keep: int = 6,
) -> dict[str, Any]:
    """Front month plus the following listed months for an IMM rate future.

    Price is the exchange quote. Implied rate is 100 - price, for both CBOT 30-day
    fed funds (ZQ) and CME 3-month SOFR (SR3). A symbol that 404s, or whose last
    trade is more than a week behind the freshest contract, is skipped.
    """
    today = datetime.now(timezone.utc).date()
    specs: list[tuple[str, str]] = []
    year, month = today.year, today.month
    for _ in range(months):
        code = _MONTH_CODE[month - 1]
        specs.append((f"{year:04d}-{month:02d}", f"{root}{code}{year % 100:02d}.{venue}"))
        month += 1
        if month == 13:
            month = 1
            year += 1

    def _one(spec: tuple[str, str]) -> dict[str, Any] | None:
        contract_month, symbol = spec
        try:
            meta, bars, host = _yahoo_daily_bars(symbol, "6mo")
        except Exception:
            return None
        quote_ts = meta.get("regularMarketTime")
        live_price = meta.get("regularMarketPrice")
        now_utc = datetime.now(timezone.utc)
        quote_age = (
            (now_utc.timestamp() - float(quote_ts))
            if isinstance(quote_ts, (int, float))
            else float("inf")
        )
        if session_open("globex", now_utc) and quote_age > 20 * 60:
            intra = _yahoo_intraday_last(symbol)
            quote_ts, live_price = _prefer_extended_quote(quote_ts, live_price, intra)
            spark = _yahoo_spark_quote(symbol)
            if spark is not None:
                spark_ts, spark_price, spark_host = spark
                if quote_ts is None or spark_ts > int(quote_ts):
                    quote_ts = spark_ts
                    live_price = spark_price
                    host = spark_host
        price = round(float(live_price if live_price is not None else bars[-1]["close"]), 4)
        prev_price = round(bars[-2]["close"], 4) if len(bars) >= 2 else None
        volume = bars[-1].get("volume")
        if volume is None:
            volume = meta.get("regularMarketVolume")
        as_of = bars[-1]["date"]
        if quote_ts:
            as_of = et_day_from_unix(quote_ts)
        history = []
        for bar in bars:
            history.append({
                "date": bar["date"],
                "value": round(100.0 - bar["close"], 4),
                "high": round(100.0 - bar["low"], 4),
                "low": round(100.0 - bar["high"], 4),
            })
        return {
            "symbol": symbol,
            "contract_month": contract_month,
            "price": price,
            "implied_rate": round(100.0 - price, 4),
            "as_of": as_of,
            "quote_ts": _unix_to_iso(quote_ts),
            "market_state": meta.get("marketState"),
            "prev_price": prev_price,
            "prev_implied_rate": round(100.0 - prev_price, 4) if prev_price is not None else None,
            "volume": int(volume) if isinstance(volume, (int, float)) else None,
            "_history": history,
            "_host": host,
        }

    loaded: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for row in ex.map(_one, specs):
            if row is not None:
                loaded.append(row)
    if not loaded:
        raise ValueError(f"No {root} futures quotes from Yahoo")

    newest = max(datetime.strptime(r["as_of"], "%Y-%m-%d").date() for r in loaded)
    fresh = [
        row for row in loaded
        if (newest - datetime.strptime(row["as_of"], "%Y-%m-%d").date()).days <= 7
    ]
    fresh.sort(key=lambda r: r["contract_month"])
    fresh = fresh[:keep]
    if not fresh:
        raise ValueError(f"No fresh {root} futures quotes")

    front = fresh[0]
    history = front.pop("_history")
    used_query2 = any(row.get("_host") == "query2" for row in fresh)
    contracts = []
    for row in fresh:
        row.pop("_history", None)
        row.pop("_host", None)
        contracts.append(row)

    current = float(front["implied_rate"])
    prev = front["prev_implied_rate"] if front["prev_implied_rate"] is not None else current
    change = current - float(prev)
    change_pct = (change / float(prev) * 100.0) if prev else 0.0
    newest_quote_ts = front.get("quote_ts")
    for row in contracts:
        stamp = row.get("quote_ts")
        if stamp and (newest_quote_ts is None or str(stamp) > str(newest_quote_ts)):
            newest_quote_ts = stamp
    # Yahoo's daily chart for SR3*.CME (and sometimes a new serial) returns a
    # single timestamp that is only the latest quote. A one-point "history"
    # draws as a dot and is not a series, so drop stubs.
    if len(history) < 5:
        history = []
    vals = [p["value"] for p in history] or [current]
    curve = " · ".join(
        f"{int(c['contract_month'][5:7])}月 {c['implied_rate']:.4f}" for c in contracts
    )
    curve_en = " · ".join(
        f"{_MONTH_EN[int(c['contract_month'][5:7]) - 1]} {c['implied_rate']:.4f}" for c in contracts
    )
    metric: dict[str, Any] = {
        "key": key,
        "category": "rates",
        "symbol": front["symbol"],
        "name_zh": name_zh,
        "name_en": name_en,
        "kanji": kanji,
        "unit": "%",
        "decimals": 4,
        "color": color,
        "value": round(current, 4),
        "price": front["price"],
        "implied_rate": round(current, 4),
        "prev_value": round(float(prev), 4),
        "change": round(change, 4),
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 4),
        "low_period": round(min(vals), 4),
        "as_of": front["as_of"],
        "quote_ts": newest_quote_ts or front.get("quote_ts"),
        "market_state": front.get("market_state"),
        "source": f"{source} (query2 fallback)" if used_query2 else source,
        "status": "ok",
        "sub_label": f"隱含利率 {curve}",
        "sub_label_en": f"Implied {curve_en}",
        "contracts": contracts,
        "history": history,
    }
    if used_query2:
        metric["fallback"] = "query2"
    return metric


_CRUDE_PRICE_MIN = 5.0
_CRUDE_PRICE_MAX = 400.0
_CRUDE_CURVE_KEEP = 6
# Probe past the six kept months so a rolled front can be dropped and the
# strip still fills M1–M6. Brent often lists one month later than WTI.
_CRUDE_CURVE_PROBE = 12
_CRUDE_CURVE_STALE_DAYS = 7
_CRUDE_HEADLINE_MATCH = 0.05


def crude_contract_candidates(
    root: str,
    today: date | None = None,
    months: int = _CRUDE_CURVE_PROBE,
) -> list[tuple[str, str]]:
    """Upcoming monthly Yahoo symbols for WTI (`CL`) or Brent (`BZ`).

    Starts at the current UTC month and walks forward. Expired nearby months
    404 or print a stale quote and are dropped later, so the strip rolls
    without a hardcoded front month. Brent usually lists one month later
    than WTI, which is why the probe is longer than the six contracts kept.
    """
    if today is None:
        today = datetime.now(timezone.utc).date()
    year, month = today.year, today.month
    specs: list[tuple[str, str]] = []
    for _ in range(max(1, int(months))):
        code = _MONTH_CODE[month - 1]
        specs.append((f"{year:04d}-{month:02d}", f"{root}{code}{year % 100:02d}.NYM"))
        month += 1
        if month == 13:
            month = 1
            year += 1
    return specs


def _prev_listed_session(day: date) -> date:
    day = day - timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def crude_last_trading_day(root: str, contract_month: str) -> date | None:
    """Exchange last-trade date for a WTI (`CL`) or Brent (`BZ`) delivery month.

    WTI: three business days before the 25th calendar day of the month before
    delivery (or before the last business day preceding the 25th).
    Brent: last business day of the second month preceding delivery.
    """
    try:
        year = int(str(contract_month)[:4])
        month = int(str(contract_month)[5:7])
    except (TypeError, ValueError):
        return None
    if not 1 <= month <= 12:
        return None
    root = str(root or "").upper()
    if root == "CL":
        prev_month = month - 1
        prev_year = year
        if prev_month == 0:
            prev_month = 12
            prev_year -= 1
        pivot = date(prev_year, prev_month, 25)
        if not is_trading_day(pivot):
            pivot = _prev_listed_session(pivot + timedelta(days=1))
        last = pivot
        for _ in range(3):
            last = _prev_listed_session(last)
        return last
    if root == "BZ":
        exp_month = month - 2
        exp_year = year
        while exp_month <= 0:
            exp_month += 12
            exp_year -= 1
        last = date(exp_year, exp_month, calendar.monthrange(exp_year, exp_month)[1])
        while not is_trading_day(last):
            last -= timedelta(days=1)
        return last
    return None


def _contract_expired(root: str, contract_month: str, today: date) -> bool:
    last = crude_last_trading_day(root, contract_month)
    return last is not None and today > last


def align_crude_contracts_to_headline(
    contracts: list[dict[str, Any]],
    headline_price: Any,
    *,
    headline_ts: str | None = None,
    match_tol: float = _CRUDE_HEADLINE_MATCH,
) -> list[dict[str, Any]]:
    """Drop nearby months until M1 matches the continuous headline quote.

    Yahoo ``CL=F`` / ``BZ=F`` roll to the next listed month while the previous
    month can still print. The curve should start at that active front.
    """
    if not contracts:
        return []
    try:
        headline = float(headline_price)
    except (TypeError, ValueError):
        return list(contracts)
    if not math.isfinite(headline):
        return list(contracts)
    best_i: int | None = None
    best_key: tuple[float, float, int] | None = None
    for idx, row in enumerate(contracts):
        try:
            price = float(row.get("price"))
        except (TypeError, ValueError):
            continue
        diff = abs(price - headline)
        if diff > float(match_tol):
            continue
        ts_gap = 0.0
        if headline_ts and row.get("quote_ts"):
            ts_gap = 0.0 if str(row.get("quote_ts")) == str(headline_ts) else 1.0
        key = (diff, ts_gap, idx)
        if best_key is None or key < best_key:
            best_key = key
            best_i = idx
    if best_i is None:
        return list(contracts)
    return list(contracts[best_i:])


def drop_inactive_crude_front(
    contracts: list[dict[str, Any]],
    headline_as_of: str | None,
) -> list[dict[str, Any]]:
    """Drop leading months whose last trade is behind the headline session."""
    if not contracts or not headline_as_of:
        return list(contracts)
    head = str(headline_as_of)[:10]
    idx = 0
    while idx < len(contracts) - 1:
        as_of = str(contracts[idx].get("as_of") or "")[:10]
        if as_of and as_of < head:
            idx += 1
            continue
        break
    return list(contracts[idx:])


def _crude_price_ok(price: Any) -> bool:
    try:
        value = float(price)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and _CRUDE_PRICE_MIN <= value <= _CRUDE_PRICE_MAX


def _yahoo_crude_contract_quote(symbol: str) -> dict[str, Any] | None:
    """Latest USD/bbl print for one monthly crude contract. None if unusable."""
    spark = _yahoo_spark_quote(symbol)
    if spark is not None:
        ts, price, host = spark
        if _crude_price_ok(price):
            as_of = et_day_from_unix(ts) if ts else datetime.now(timezone.utc).date().isoformat()
            return {
                "symbol": symbol,
                "price": round(float(price), 2),
                "as_of": as_of,
                "quote_ts": _unix_to_iso(ts),
                "host": host,
            }
    try:
        meta, bars, host = _yahoo_daily_bars(symbol, "5d")
    except Exception:
        return None
    if not bars:
        return None
    price = bars[-1].get("close")
    if not _crude_price_ok(price):
        live = meta.get("regularMarketPrice")
        if not _crude_price_ok(live):
            return None
        price = live
    as_of = bars[-1]["date"]
    ts = meta.get("regularMarketTime")
    if ts:
        as_of = et_day_from_unix(ts)
    return {
        "symbol": symbol,
        "price": round(float(price), 2),
        "as_of": as_of,
        "quote_ts": _unix_to_iso(ts),
        "host": host,
    }


def _month_label_en(contract_month: str) -> str:
    try:
        month = int(str(contract_month)[5:7])
        year = str(contract_month)[2:4]
    except (TypeError, ValueError):
        return str(contract_month)
    if not 1 <= month <= 12:
        return str(contract_month)
    return f"{_MONTH_EN[month - 1]} {year}"


def summarize_crude_curve(contracts: list[dict[str, Any]]) -> dict[str, Any]:
    """M1–M6 calendar spread and curve shape. Spread is M1 minus M6."""
    if not contracts:
        return {
            "structure": None,
            "m1_m6_spread": None,
            "contracts": [],
        }
    front = float(contracts[0]["price"])
    labeled: list[dict[str, Any]] = []
    for idx, row in enumerate(contracts):
        item = dict(row)
        price = float(item["price"])
        item["price"] = round(price, 2)
        item["spread_vs_m1"] = round(price - front, 2)
        item["tenor"] = f"M{idx + 1}"
        item["label_en"] = _month_label_en(str(item.get("contract_month") or ""))
        labeled.append(item)
    last = float(labeled[-1]["price"])
    spread = round(front - last, 2)
    if last < front - 0.005:
        structure = "backwardation"
    elif last > front + 0.005:
        structure = "contango"
    else:
        structure = "flat"
    as_of = max((str(c.get("as_of") or "") for c in labeled), default="")
    return {
        "structure": structure,
        "m1_m6_spread": spread,
        "as_of": as_of or None,
        "unit": "USD/bbl",
        "contracts": labeled,
    }


def _usable_crude_curve(curve: Any) -> bool:
    if not isinstance(curve, dict):
        return False
    contracts = curve.get("contracts")
    if not isinstance(contracts, list) or len(contracts) < 2:
        return False
    return all(_crude_price_ok((c or {}).get("price")) for c in contracts)


def _curve_contracts_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    contracts = []
    for row in rows:
        contracts.append({
            "symbol": row["symbol"],
            "contract_month": row["contract_month"],
            "price": row["price"],
            "as_of": row["as_of"],
            "quote_ts": row.get("quote_ts"),
        })
    return contracts


def prune_crude_curve_rows(
    rows: list[dict[str, Any]],
    root: str,
    *,
    today: date | None = None,
    headline_price: Any = None,
    headline_as_of: str | None = None,
    headline_ts: str | None = None,
    keep: int = _CRUDE_CURVE_KEEP,
) -> list[dict[str, Any]]:
    """Keep the active front plus deferred months, aligned to the headline."""
    if today is None:
        today = datetime.now(timezone.utc).date()
    live = [
        row for row in rows
        if not _contract_expired(root, str(row.get("contract_month") or ""), today)
    ]
    if not live:
        live = list(rows)
    newest = max(datetime.strptime(str(r["as_of"])[:10], "%Y-%m-%d").date() for r in live)
    fresh = [
        row for row in live
        if (newest - datetime.strptime(str(row["as_of"])[:10], "%Y-%m-%d").date()).days <= _CRUDE_CURVE_STALE_DAYS
    ]
    fresh.sort(key=lambda r: r["contract_month"])
    fresh = drop_inactive_crude_front(fresh, headline_as_of)
    fresh = align_crude_contracts_to_headline(
        fresh, headline_price, headline_ts=headline_ts
    )
    return fresh[:keep]


def fetch_crude_forward_curve(
    root: str,
    *,
    today: date | None = None,
    probe: int = _CRUDE_CURVE_PROBE,
    keep: int = _CRUDE_CURVE_KEEP,
    headline_price: Any = None,
    headline_as_of: str | None = None,
    headline_ts: str | None = None,
) -> dict[str, Any]:
    """First ``keep`` active monthly contracts for a crude root.

    Individual Yahoo misses are skipped. A symbol whose last trade is more
    than a week behind the freshest quoted month is treated as expired.
    Nearby months that have already rolled off the continuous headline
    ``CL=F`` / ``BZ=F`` quote are dropped so M1 matches the active front.
    """
    if today is None:
        today = datetime.now(timezone.utc).date()
    specs = crude_contract_candidates(root, today=today, months=probe)

    def _one(spec: tuple[str, str]) -> dict[str, Any] | None:
        contract_month, symbol = spec
        quote = _yahoo_crude_contract_quote(symbol)
        if quote is None:
            return None
        quote["contract_month"] = contract_month
        return quote

    loaded: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for row in ex.map(_one, specs):
            if row is not None:
                loaded.append(row)
    if not loaded:
        raise ValueError(f"No {root} monthly crude quotes from Yahoo")

    fresh = prune_crude_curve_rows(
        loaded,
        root,
        today=today,
        headline_price=headline_price,
        headline_as_of=headline_as_of,
        headline_ts=headline_ts,
        keep=keep,
    )
    if len(fresh) < 2:
        raise ValueError(f"No fresh {root} monthly crude quotes")
    used_query2 = any(row.get("host") == "query2" for row in fresh)
    contracts = _curve_contracts_from_rows(fresh)
    curve = summarize_crude_curve(contracts)
    curve["root"] = root
    curve["source"] = (
        f"Yahoo Finance ({root} monthly, query2 fallback)"
        if used_query2
        else f"Yahoo Finance ({root} monthly)"
    )
    if used_query2:
        curve["fallback"] = "query2"
    return curve


def realign_crude_curve(
    curve: dict[str, Any] | None,
    root: str,
    *,
    today: date | None = None,
    headline_price: Any = None,
    headline_as_of: str | None = None,
    headline_ts: str | None = None,
    keep: int = _CRUDE_CURVE_KEEP,
) -> dict[str, Any] | None:
    """Re-prune a stored strip against the current headline quote."""
    if not isinstance(curve, dict):
        return None
    rows = curve.get("contracts")
    if not isinstance(rows, list) or not rows:
        return None
    pruned = prune_crude_curve_rows(
        [dict(row) for row in rows if isinstance(row, dict)],
        root,
        today=today,
        headline_price=headline_price,
        headline_as_of=headline_as_of,
        headline_ts=headline_ts,
        keep=keep,
    )
    if len(pruned) < 2:
        return None
    aligned = summarize_crude_curve(_curve_contracts_from_rows(pruned))
    aligned["root"] = curve.get("root") or root
    if curve.get("source"):
        aligned["source"] = curve["source"]
    if curve.get("fallback"):
        aligned["fallback"] = curve["fallback"]
    return aligned


def attach_crude_forward_curve(
    metric: dict[str, Any],
    root: str,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach a 6-month curve without failing the headline crude quote.

    A complete six-contract strip replaces the previous curve. A short or
    failed probe keeps the last good curve when one exists.
    """
    prev_curve = None
    if isinstance(previous, dict):
        prev_curve = previous.get("forward_curve")
    headline_price = metric.get("value")
    headline_as_of = metric.get("as_of")
    headline_ts = metric.get("quote_ts")
    try:
        curve = fetch_crude_forward_curve(
            root,
            headline_price=headline_price,
            headline_as_of=str(headline_as_of) if headline_as_of else None,
            headline_ts=str(headline_ts) if headline_ts else None,
        )
    except Exception:
        curve = None
    if isinstance(curve, dict) and len(curve.get("contracts") or []) >= _CRUDE_CURVE_KEEP:
        metric["forward_curve"] = curve
        return metric
    aligned_prev = realign_crude_curve(
        prev_curve if isinstance(prev_curve, dict) else None,
        root,
        headline_price=headline_price,
        headline_as_of=str(headline_as_of) if headline_as_of else None,
        headline_ts=str(headline_ts) if headline_ts else None,
    )
    if _usable_crude_curve(aligned_prev) and len((aligned_prev or {}).get("contracts") or []) >= _CRUDE_CURVE_KEEP:
        metric["forward_curve"] = aligned_prev
        metric["forward_curve_fallback"] = "previous"
        return metric
    if _usable_crude_curve(prev_curve):
        metric["forward_curve"] = copy.deepcopy(prev_curve)
        metric["forward_curve_fallback"] = "previous"
        return metric
    if isinstance(curve, dict) and _usable_crude_curve(curve):
        metric["forward_curve"] = curve
    elif _usable_crude_curve(aligned_prev):
        metric["forward_curve"] = aligned_prev
        metric["forward_curve_fallback"] = "previous"
    return metric


def fetch_crude_oil(
    symbol: str,
    key: str,
    name_zh: str,
    name_en: str,
    kanji: str,
    color: str,
    root: str,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    metric = fetch_yahoo_series(
        symbol, key, "commodities", name_zh, name_en, kanji, "USD", color, decimals=2
    )
    try:
        attach_crude_forward_curve(metric, root, previous)
    except Exception:
        prev_curve = previous.get("forward_curve") if isinstance(previous, dict) else None
        if _usable_crude_curve(prev_curve):
            metric["forward_curve"] = copy.deepcopy(prev_curve)
            metric["forward_curve_fallback"] = "previous"
    return metric


def _sofr_points(start: str, end: str) -> list[tuple[str, float]]:
    url = (
        "https://markets.newyorkfed.org/api/rates/secured/sofr/search.json"
        f"?startDate={start}&endDate={end}"
    )
    raw = json.loads(_http_get(url, timeout=20).decode("utf-8"))
    rates = raw.get("refRates") or []
    points: list[tuple[str, float]] = []
    for row in rates:
        day = row.get("effectiveDate")
        rate = row.get("percentRate")
        if not day or rate is None:
            continue
        points.append((str(day), float(rate)))
    if not points:
        raise ValueError("Empty NY Fed SOFR response")
    points.sort()
    return points


def _iorb_points(start: str) -> tuple[list[tuple[str, float]], str]:
    """FRED IORB is a step: it changes on the FOMC effective date, the day
    after the announcement, and then holds."""
    points, origin = fred_series_points("IORB", start)
    if not points:
        raise ValueError("FRED IORB had no observations")
    points.sort()
    return points, origin


def _rate_on_or_before(rows: list[tuple[str, float]], day: str) -> float | None:
    found: float | None = None
    for stamp, value in rows:
        if stamp <= day:
            found = value
        else:
            break
    return found


def build_sofr_iorb_history(
    sofr: list[tuple[str, float]],
    iorb: list[tuple[str, float]],
) -> list[dict[str, Any]]:
    """Daily spread in basis points. IORB is the rate in effect that day."""
    history: list[dict[str, Any]] = []
    for day, sofr_rate in sofr:
        iorb_rate = _rate_on_or_before(iorb, day)
        if iorb_rate is None:
            continue
        spread = round((sofr_rate - iorb_rate) * 100.0, 1)
        history.append({
            "date": day,
            "value": spread,
            "sofr": round(sofr_rate, 4),
            "iorb": round(iorb_rate, 4),
            "high": spread,
            "low": spread,
        })
    return history


def fetch_sr3() -> dict[str, Any]:
    """SOFR minus IORB, in basis points, with the SR3 futures strip attached.

    SOFR is the prior business day's rate, published around 08:00 ET.
    IORB steps on the FOMC effective date. The futures curve stays on
    ``contracts`` for the premarket read; Yahoo's SR3 chart is only the
    latest quote, so that one-point stub is not used as the chart.
    The lookback covers the liquidity composite's one-year z-score window.
    """
    end = datetime.now(timezone.utc).date()
    start = (end - timedelta(days=1100)).isoformat()
    iorb_points, iorb_origin = _iorb_points(start)
    history = build_sofr_iorb_history(_sofr_points(start, end.isoformat()), iorb_points)
    if len(history) < 2:
        raise ValueError("SOFR−IORB history was empty")
    span_days = (
        datetime.strptime(history[-1]["date"], "%Y-%m-%d").date()
        - datetime.strptime(history[0]["date"], "%Y-%m-%d").date()
    ).days
    if span_days < 360:
        raise ValueError(f"SOFR−IORB history spans {span_days} days, wanted at least 1 year")

    latest = history[-1]
    prev = history[-2]
    spread = float(latest["value"])
    prev_spread = float(prev["value"])
    change = round(spread - prev_spread, 1)
    vals = [p["value"] for p in history]
    sign = "+" if spread > 0 else ""
    contracts: list[dict[str, Any]] = []
    front_symbol = "SR3"
    front_price = None
    front_implied = None
    futures_as_of = None
    try:
        curve = fetch_futures_curve(
            "SR3", "CME", "sr3",
            "SOFR−IORB 利差", "SOFR−IORB SPREAD", "差", "#818cf8",
            "Yahoo Finance (CME SR3)",
        )
        contracts = curve.get("contracts") or []
        front_symbol = curve.get("symbol") or front_symbol
        front_price = curve.get("price")
        front_implied = curve.get("implied_rate")
        futures_as_of = curve.get("as_of")
    except Exception:
        contracts = []

    curve_zh = " · ".join(
        f"{int(c['contract_month'][5:7])}月 {c['implied_rate']:.2f}%" for c in contracts
    )
    curve_en = " · ".join(
        f"{_MONTH_EN[int(c['contract_month'][5:7]) - 1]} {c['implied_rate']:.2f}%" for c in contracts
    )
    metric = {
        "key": "sr3",
        "category": "rates",
        "symbol": "SOFR-IORB",
        "name_zh": "SOFR−IORB 利差",
        "name_en": "SOFR−IORB SPREAD",
        "kanji": "差",
        "unit": "bp",
        "decimals": 1,
        "color": "#818cf8",
        "value": spread,
        "display_override": f"{sign}{spread:.1f} bp",
        "sofr": latest["sofr"],
        "iorb": latest["iorb"],
        "spread_bp": spread,
        "sub_label": f"SOFR {latest['sofr']:.2f}% · IORB {latest['iorb']:.2f}%",
        "sub_label_en": f"SOFR {latest['sofr']:.2f}% · IORB {latest['iorb']:.2f}%",
        "futures_label": curve_zh,
        "futures_label_en": curve_en,
        "prev_value": prev_spread,
        "change": change,
        "change_pct": change,
        "delta_unit": "bp",
        "liquidity_sign": -1,
        "high_period": round(max(vals), 1),
        "low_period": round(min(vals), 1),
        "as_of": latest["date"],
        "source": (
            "NY Fed SOFR − ALFRED IORB"
            if iorb_origin == "alfred"
            else "NY Fed SOFR − FRED IORB"
        ),
        "status": "ok",
        "chart_style": "spread",
        "history": history,
        "contracts": contracts,
        "price": front_price,
        "implied_rate": front_implied,
        "futures_symbol": front_symbol,
        "futures_as_of": futures_as_of,
    }
    if iorb_origin == "alfred":
        metric["fallback"] = "alfred_iorb"
    return metric


# An implied post-meeting rate more than this far from the rate going in is
# not a policy path (the skipped Dec 2026 meeting produced +213bp and then
# −360bp). Those meetings are omitted instead of published.
_MAX_FOMC_MOVE = 1.0


def implied_fomc_path(
    contracts: list[dict[str, Any]],
    effr: float,
    as_of: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Market-implied EFFR after FOMC decisions, from the ZQ curve.

    The contract price is the expected calendar-day average EFFR for that month.
    Days through the announcement date stay at the rate going in. The new rate
    starts the next day. The path starts at the current or most recent meeting
    when that month's contract is still quoted (ZQZ26 on 2026-12-09), then the
    next meeting, so a later month is not solved against a stale EFFR.
    October 2027 is not a policy meeting.

    Returns ``(path, omitted)``. A meeting whose implied move exceeds 100bp,
    or whose solved rate is outside 0–20%, is omitted and the chain stops.
    """
    by_month = {
        c["contract_month"]: c
        for c in contracts
        if c.get("contract_month") and c.get("implied_rate") is not None
    }
    try:
        as_of_d = datetime.strptime(as_of, "%Y-%m-%d").date()
    except ValueError:
        return [], []
    meetings = [datetime.strptime(ds, "%Y-%m-%d").date() for ds in _FOMC_DECISION_DATES]
    anchor = None
    for meeting in meetings:
        if meeting <= as_of_d:
            anchor = meeting
        else:
            break
    start = meetings.index(anchor) if anchor is not None else 0
    rate_before = float(effr)
    out: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    for meeting in meetings[start:]:
        if len(out) >= 2:
            break
        contract = by_month.get(f"{meeting.year:04d}-{meeting.month:02d}")
        if contract is None:
            if meeting >= as_of_d:
                break
            continue
        n_days = calendar.monthrange(meeting.year, meeting.month)[1]
        days_before = meeting.day
        days_after = n_days - days_before
        if days_after <= 0:
            break
        implied = float(contract["implied_rate"])
        post = (implied * n_days - days_before * rate_before) / days_after
        move = post - rate_before
        row = {
            "meeting_date": meeting.isoformat(),
            "contract": contract.get("symbol"),
            "contract_month": contract.get("contract_month"),
            "futures_implied_avg": round(implied, 4),
            "rate_before": round(rate_before, 4),
            "implied_rate": round(post, 4),
            "days_before": days_before,
            "days_after": days_after,
            "move_bp": round(move * 100.0, 1),
        }
        if abs(move) > _MAX_FOMC_MOVE or not 0.0 < post < 20.0:
            row["omitted"] = True
            row["reason"] = "implied move exceeds 100bp" if abs(move) > _MAX_FOMC_MOVE else "implied rate out of range"
            omitted.append(row)
            break
        out.append(row)
        rate_before = post
    return out, omitted


def load_cache() -> dict[str, Any] | None:
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def save_cache(payload: dict[str, Any]) -> None:
    try:
        CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _tasks(prev_metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "cds": lambda: fetch_us_5y_cds(),
        "us2y": lambda: fetch_us_2y(),
        "us10y": lambda: fetch_yahoo_series(
            "^TNX", "us10y", "rates", "美國 10Y 國債收益率", "US 10Y TREASURY YIELD", "債", "%", "#00f5ff", decimals=3
        ),
        "fed": lambda: fetch_fed_rate(),
        "zq": lambda: fetch_futures_curve(
            "ZQ", "CBT", "zq",
            "30日聯邦基金期貨", "30D FED FUNDS FUTURES", "期", "#f59e0b",
            "Yahoo Finance (CBOT ZQ)",
        ),
        "sr3": lambda: fetch_sr3(),
        "wti": lambda: fetch_crude_oil(
            "CL=F", "wti", "WTI 輕質原油", "WTI CRUDE OIL", "油", "#ff9e00", "CL",
            prev_metrics.get("wti"),
        ),
        "brent": lambda: fetch_crude_oil(
            "BZ=F", "brent", "布蘭特原油", "BRENT CRUDE OIL", "燃", "#00ff9d", "BZ",
            prev_metrics.get("brent"),
        ),
        "gold": lambda: fetch_spot_metal(
            "XAU", "GC=F", "gold", "黃金現貨", "SPOT GOLD (XAU/USD)", "金", "USD/oz", "#ffd700", decimals=2
        ),
        "silver": lambda: fetch_spot_metal(
            "XAG", "SI=F", "silver", "白銀現貨", "SPOT SILVER (XAG/USD)", "銀", "USD/oz", "#d8e6ff", decimals=2
        ),
        "copper": lambda: fetch_spot_metal(
            "HG", "HG=F", "copper", "銅價現貨", "SPOT COPPER (HG/USD)", "銅", "USD/lb", "#ff6b35", decimals=3
        ),
        "jmic": lambda: fetch_jmic(prev_metrics.get("jmic")),
        "vix": lambda: fetch_yahoo_series(
            "^VIX", "vix", "sentiment", "VIX 恐慌指數", "CBOE VIX INDEX", "恐", "pts", "#ff2a85", decimals=2
        ),
        "vix3m": lambda: fetch_yahoo_series(
            "^VIX3M", "vix3m", "sentiment", "VIX3M 三月波動率", "CBOE VIX3M INDEX", "波", "pts", "#b366ff", decimals=2
        ),
        "aaii": lambda: fetch_aaii_sentiment(),
        "cboe_pcr": lambda: fetch_cboe_equity_pcr(),
        "dealer_gex": lambda: fetch_dealer_gex(prev_metrics.get("dealer_gex")),
        "spx_breadth_50": lambda: fetch_spx_breadth(prev_metrics.get("spx_breadth_50")),
        "naaim": lambda: fetch_naaim_exposure(),
        "margin_debt": lambda: fetch_finra_margin_debt(),
        "insider_ratio": lambda: fetch_insider_ratio(prev_metrics.get("insider_ratio")),
        "bofa_bb": lambda: fetch_bofa_bull_bear(prev_metrics.get("bofa_bb")),
        "walcl": lambda: fetch_walcl(),
        "tga": lambda: fetch_tga(),
        "rrp": lambda: fetch_rrp(),
        "reserves": lambda: fetch_reserves(),
        "srf": lambda: fetch_srf(),
        "hy_oas": lambda: fetch_hy_oas(),
        "nfci": lambda: fetch_nfci(),
    }


def _derived(metrics: dict[str, Any]) -> dict[str, Any]:
    derived: dict[str, Any] = {}
    vix_m = metrics.get("vix") or {}
    vix3_m = metrics.get("vix3m") or {}
    if vix_m.get("value") and vix3_m.get("value"):
        vix_day = str(vix_m.get("as_of") or "")[:10]
        vix3_day = str(vix3_m.get("as_of") or "")[:10]
        if vix_day and vix3_day and vix_day == vix3_day:
            ratio = vix_m["value"] / vix3_m["value"]
            derived["vix_ratio"] = round(ratio, 3)
            derived["vix_ratio_mixed_date"] = False
            if ratio >= 1.0:
                derived["vix_regime"] = "倒掛警戒 (Backwardation)"
                derived["vix_alert"] = "danger"
            elif ratio >= 0.90:
                derived["vix_regime"] = "緊繃觀察 (Elevated)"
                derived["vix_alert"] = "warn"
            else:
                derived["vix_regime"] = "正價差常態 (Contango)"
                derived["vix_alert"] = "ok"
        else:
            derived["vix_ratio"] = None
            derived["vix_ratio_mixed_date"] = True
            derived["vix_ratio_dates"] = {"vix": vix_day, "vix3m": vix3_day}
            derived["vix_regime"] = f"日期不同步 ({vix_day or '?'} vs {vix3_day or '?'})"
            derived["vix_alert"] = "mixed"

    if "brent" in metrics and "wti" in metrics and metrics["brent"].get("value") and metrics["wti"].get("value"):
        derived["brent_wti_spread"] = round(metrics["brent"]["value"] - metrics["wti"]["value"], 2)

    if "us10y" in metrics and "fed" in metrics and metrics["us10y"].get("value") and metrics["fed"].get("value"):
        derived["yield_minus_effr"] = round(metrics["us10y"]["value"] - metrics["fed"]["value"], 2)

    zq = metrics.get("zq") or {}
    fed = metrics.get("fed") or {}
    if zq.get("status") == "ok" and zq.get("contracts") and fed.get("value") is not None:
        fomc, omitted = implied_fomc_path(zq["contracts"], float(fed["value"]), str(zq.get("as_of") or ""))
        if fomc:
            zq["fomc_implied"] = fomc
            derived["fomc_implied"] = fomc
            derived["fomc_implied_method"] = (
                "ZQ prices the calendar-day average EFFR for the contract month. "
                "The path starts at the current or most recent meeting when that month is still quoted "
                "(ZQZ26 for December 2026, including the decision day), then the next meeting. "
                "Days through the announcement stay at the rate going in; the new rate starts the next day. "
                "A solved move beyond 100bp is omitted and the chain stops."
            )
        if omitted:
            derived["fomc_implied_omitted"] = omitted

    if "cds" in metrics and metrics["cds"].get("implied_pd_5y") is not None:
        derived["us_cds_pd_5y"] = metrics["cds"]["implied_pd_5y"]

    if "gold" in metrics and "silver" in metrics and metrics["gold"].get("value") and metrics["silver"].get("value"):
        derived["gold_silver_ratio"] = round(metrics["gold"]["value"] / metrics["silver"]["value"], 2)
    return derived


def _prev_errors(doc: dict[str, Any] | None, order_set: set[str]) -> dict[str, str]:
    if not isinstance(doc, dict):
        return {}
    raw = doc.get("errors")
    if not isinstance(raw, dict) and isinstance(doc.get("payload"), dict):
        raw = doc["payload"].get("errors")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(k) in order_set and v}


def _record_fetch_failure(
    metrics: dict[str, Any],
    errors: dict[str, str],
    key: str,
    msg: str,
    now_iso: str,
) -> None:
    errors[key] = msg
    err_obj = {"at": now_iso, "msg": msg}
    prev = metrics.get(key)
    if prev and str(prev.get("status") or "") != "error" and prev.get("value") is not None:
        if not prev.get("last_ok_at"):
            prev["last_ok_at"] = prev.get("fetched_at") or prev.get("quote_ts") or now_iso
        prev["fetch_error"] = err_obj
    else:
        metrics[key] = {
            "key": key,
            "status": "error",
            "error": msg,
            "fetch_error": err_obj,
            "history": [],
        }


def _run_task_with_retry(fn: Any, deadline: float, retry_delay: float = 1.0) -> Any:
    try:
        return fn()
    except Exception:
        remaining = deadline - time.monotonic()
        if remaining <= max(retry_delay + 0.5, 0.2):
            raise
        if retry_delay > 0:
            time.sleep(min(retry_delay, max(0.0, remaining - 0.5)))
        return fn()


def fetch_metrics(
    only: list[str] | None = None,
    previous: dict[str, Any] | None = None,
    *,
    timeout: float = 150.0,
    retry_delay: float = 1.0,
) -> dict[str, Any]:
    """Fetch ``only`` keys (or every key) and merge onto ``previous``.

    A failed key keeps the last good reading and attaches ``fetch_error`` and
    ``last_ok_at``; ``payload.errors`` persists across runs until a key succeeds.
    Keys not in ``ORDER`` are dropped when copying ``previous`` forward.
    """
    now = datetime.now(timezone.utc)
    now_iso = iso_utc(now)
    if previous is None:
        previous = load_cache() or {}
    order_set = set(ORDER)
    prev_metrics = metrics_of(previous)
    tasks = _tasks(prev_metrics)
    if only is not None:
        wanted = set(only)
        tasks = {key: fn for key, fn in tasks.items() if key in wanted}

    metrics: dict[str, Any] = {}
    for key, prev in prev_metrics.items():
        if key in order_set:
            metrics[key] = copy.deepcopy(prev)
    errors = _prev_errors(previous, order_set)
    fetched_keys: list[str] = []

    if tasks:
        deadline = time.monotonic() + float(timeout)
        ex = ThreadPoolExecutor(max_workers=12)
        completed: set[str] = set()
        try:
            fut_map = {
                ex.submit(_run_task_with_retry, fn, deadline, retry_delay): key
                for key, fn in tasks.items()
            }
            try:
                for fut in as_completed(fut_map, timeout=timeout):
                    key = fut_map[fut]
                    completed.add(key)
                    try:
                        res = fut.result()
                        res.pop("fetch_error", None)
                        res["last_ok_at"] = now_iso
                        metrics[key] = res
                        errors.pop(key, None)
                        annotate(metrics[key], now, fetched=True)
                        fetched_keys.append(key)
                    except Exception as exc:
                        _record_fetch_failure(metrics, errors, key, str(exc), now_iso)
            except TimeoutError:
                for fut, key in fut_map.items():
                    if key in completed:
                        continue
                    _record_fetch_failure(
                        metrics,
                        errors,
                        key,
                        f"fetch timed out after {int(timeout)}s",
                        now_iso,
                    )
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    for key, metric in metrics.items():
        if key not in fetched_keys:
            annotate(metric, now, fetched=False)

    try:
        for key in attach_liquidity(metrics):
            metrics[key].pop("fetch_error", None)
            errors.pop(key, None)
            annotate(metrics[key], now, fetched=True)
            if key not in fetched_keys:
                fetched_keys.append(key)
    except Exception as exc:
        _record_fetch_failure(metrics, errors, "liq_score", str(exc), now_iso)

    now_local = datetime.now(TZ_TAIPEI)
    payload = {
        "updated_at": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_ts": now_local.timestamp(),
        "timezone": "UTC+8",
        "metrics": metrics,
        "derived": _derived(metrics),
        "errors": errors,
        "order": list(ORDER),
        "live_keys": list(LIVE_KEYS),
        "fomc_decision_dates": list(_FOMC_DECISION_DATES),
        "fetched_keys": fetched_keys,
    }
    save_cache(payload)
    return payload


def fetch_all_metrics() -> dict[str, Any]:
    """Fetch every indicator in parallel, preserving cached values on partial failure."""
    return fetch_metrics(None, None)


if __name__ == "__main__":
    res = fetch_all_metrics()
    print(f"Updated at: {res['updated_at']} | Errors: {res['errors']}")
    for k in res["order"]:
        m = res["metrics"][k]
        print(
            f"  {k:13s} | {m.get('name_zh','?'):16s} | "
            f"{m.get('display_override') or m.get('value')} {m.get('unit',''):6s} | "
            f"status={m.get('status')} | pts={len(m.get('history',[]))} | as_of={m.get('as_of')} | src={m.get('source')}"
        )
        for c in m.get("contracts") or []:
            print(
                f"    {c.get('symbol'):16s} {c.get('contract_month')} "
                f"price={c.get('price')} implied={c.get('implied_rate')} as_of={c.get('as_of')}"
            )
        curve = m.get("forward_curve") or {}
        for c in curve.get("contracts") or []:
            print(
                f"    {c.get('tenor') or '':3s} {c.get('symbol'):16s} {c.get('contract_month')} "
                f"price={c.get('price')} spread_vs_m1={c.get('spread_vs_m1')} as_of={c.get('as_of')}"
            )
        if curve.get("structure"):
            print(
                f"    curve {curve.get('structure')} M1-M6={curve.get('m1_m6_spread')} "
                f"as_of={curve.get('as_of')}"
            )
        for meeting in m.get("fomc_implied") or []:
            print(
                f"    FOMC {meeting.get('meeting_date')} implied={meeting.get('implied_rate')} "
                f"before={meeting.get('rate_before')} via {meeting.get('contract')}"
            )
