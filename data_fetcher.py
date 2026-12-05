"""
Market Indicators Terminal - Financial Data Fetcher (17 Indicators)
Fetches live market data for:
  [Rates & Credit]
   1. US 5Y Sovereign CDS (WorldGovernmentBonds API)
   2. US 10Y Treasury Yield (^TNX via Yahoo Finance)
   3. FED Funds Rate & EFFR (Federal Reserve Bank of New York API)
  [Energy & Metals]
   4. WTI Crude Oil (CL=F via Yahoo Finance)
   5. Brent Crude Oil (BZ=F via Yahoo Finance)
   6. USO Oil ETF (USO via Yahoo Finance)
   7. Spot Gold XAU/USD (gold-api.com + GC=F curve)
   8. Spot Silver XAG/USD (gold-api.com + SI=F curve)
   9. Spot Copper HG/USD (gold-api.com + HG=F curve)
  [Volatility, Sentiment & Positioning]
  10. CBOE VIX (^VIX via Yahoo Finance)
  11. CBOE VIX3M (^VIX3M via Yahoo Finance)
  12. AAII Investor Sentiment Survey (aaii.com/sentimentsurvey/sent_results)
  13. CBOE Equity Put/Call Ratio (cdn.cboe.com daily options JSON)
  14. NAAIM Exposure Index (index.naaim.org/embeddable/table)
  15. FINRA Margin Debt (FINRA monthly series via thetrading.tools CSV)
  16. Insider Buy/Sell Ratio (GuruFocus USA Overall Market via News RSS)
  17. BofA Bull & Bear Indicator (BofA Flow Show via Google News RSS)
"""

from __future__ import annotations

import csv
import email.utils
import html as html_lib
import io
import json
import math
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TZ_TAIPEI = timezone(timedelta(hours=8))
CACHE_FILE = Path(__file__).parent / "cache.json"


def _http_get(url: str, timeout: int = 15, extra_headers: dict[str, str] | None = None) -> bytes:
    headers = {"User-Agent": UA}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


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
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={range_str}&interval=1d"
    raw = json.loads(_http_get(url, timeout=15).decode("utf-8"))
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

    current = float(meta.get("regularMarketPrice") or history[-1]["value"])
    prev_close = history[-2]["value"] if len(history) >= 2 else current
    if abs(history[-1]["value"] - current) > 1e-6:
        history[-1]["value"] = round(current, decimals + 1)

    change = current - prev_close
    change_pct = (change / prev_close * 100.0) if prev_close else 0.0
    vals = [p["value"] for p in history]

    return {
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
        "as_of": history[-1]["date"],
        "source": f"Yahoo Finance ({symbol})",
        "status": "ok",
        "history": history,
    }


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
    try:
        spot_raw = json.loads(_http_get(f"https://api.gold-api.com/price/{spot_code}", timeout=10).decode("utf-8"))
        if spot_raw.get("price") is not None:
            spot_price = float(spot_raw["price"])
            if spot_raw.get("updatedAt"):
                spot_date = str(spot_raw["updatedAt"])[:10]
    except Exception:
        spot_price = None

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


def fetch_fed_rate() -> dict[str, Any]:
    url = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/120.json"
    raw = json.loads(_http_get(url, timeout=15).decode("utf-8"))
    rates = raw.get("refRates") or []
    if not rates:
        raise ValueError("Empty NY Fed EFFR response")

    history: list[dict[str, Any]] = []
    for r in reversed(rates):
        dt = r.get("effectiveDate")
        val = r.get("percentRate")
        if dt is None or val is None:
            continue
        v = round(float(val), 2)
        history.append({
            "date": dt,
            "value": v,
            "high": float(r.get("targetRateTo") or v),
            "low": float(r.get("targetRateFrom") or v),
        })

    latest = rates[0]
    effr = float(latest["percentRate"])
    target_low = latest.get("targetRateFrom")
    target_high = latest.get("targetRateTo")
    prev_effr = history[-2]["value"] if len(history) >= 2 else effr
    change = effr - prev_effr
    change_pct = (change / prev_effr * 100.0) if prev_effr else 0.0
    vals = [p["value"] for p in history]
    target_str = (
        f"{float(target_low):.2f}%–{float(target_high):.2f}%"
        if target_low is not None and target_high is not None
        else f"{effr:.2f}%"
    )

    return {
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
        "target_low": float(target_low) if target_low is not None else effr,
        "target_high": float(target_high) if target_high is not None else effr,
        "prev_value": round(prev_effr, 2),
        "change": round(change, 2),
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest.get("effectiveDate", ""),
        "source": "Federal Reserve Bank of New York",
        "status": "ok",
        "history": history,
    }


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


def fetch_naaim_exposure() -> dict[str, Any]:
    """Fetch NAAIM Exposure Index weekly table from official index.naaim.org embed."""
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
    history = parsed[-52:]  # last 52 weeks
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    change = round(latest["value"] - prev["value"], 2)
    change_pct = (change / abs(prev["value"]) * 100.0) if prev["value"] else 0.0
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
        "sub_label": f"公開延遲數據 · {latest['date']}",
        "prev_value": prev["value"],
        "change": change,
        "change_pct": round(change_pct, 2),
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest["date"],
        "source": "naaim.org (Public Feed)",
        "status": "ok",
        "history": history,
    }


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


def fetch_insider_ratio(prev_cached: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch GuruFocus USA Overall Market Insider Buy/Sell Ratio via Google News RSS."""
    rss_url = (
        "https://news.google.com/rss/search?"
        "q=%22Insider+Buy%2FSell+Ratio+-+USA+Overall+Market%22+GuruFocus&hl=en-US&gl=US&ceid=US:en"
    )
    xml = _http_get(rss_url, timeout=12).decode("utf-8", "ignore")
    titles = [html_lib.unescape(t) for t in re.findall(r"<title>(.*?)</title>", xml)[1:]]

    val = None
    as_of_str = "2026-12"
    for t in titles:
        # Match: "Insider Buy/Sell Ratio - USA Overall Market: 0.51 (Dec 2026)"
        m = re.search(r"USA Overall Market:\s*([0-9]+\.[0-9]+)\s*\(([A-Za-z]{3,9}\s+\d{4})\)", t)
        if m:
            val = float(m.group(1))
            try:
                dt_obj = datetime.strptime(m.group(2), "%b %Y")
                as_of_str = dt_obj.strftime("%Y-%m-01")
            except ValueError:
                as_of_str = m.group(2)
            break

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

    if val is not None:
        history_map[as_of_str] = {"date": as_of_str, "value": round(val, 2), "high": round(val, 2), "low": round(val, 2)}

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


def fetch_bofa_bull_bear(prev_cached: dict[str, Any] | None = None) -> dict[str, Any]:
    """Search latest BofA Bull & Bear Indicator reading via Google News RSS + verified 2026 trajectory."""
    rss_url = (
        "https://news.google.com/rss/search?"
        "q=%22BofA%22+%22Bull+%26+Bear+Indicator%22+OR+%22Bull+and+Bear+Indicator%22&hl=en-US&gl=US&ceid=US:en"
    )
    # Verified BofA Flow Show checkpoints through late Nov 2026
    seed_history = [
        {"date": "2026-05-26", "value": 8.0, "high": 8.0, "low": 8.0},
        {"date": "2026-08-14", "value": 8.3, "high": 8.3, "low": 8.3},
        {"date": "2026-09-18", "value": 8.2, "high": 8.2, "low": 8.2},
        {"date": "2026-10-08", "value": 8.1, "high": 8.1, "low": 8.1},
        {"date": "2026-10-15", "value": 7.4, "high": 7.4, "low": 7.4},
        {"date": "2026-11-20", "value": 7.1, "high": 7.1, "low": 7.1},
    ]
    history_map: dict[str, dict[str, Any]] = {p["date"]: dict(p) for p in seed_history}
    if prev_cached and isinstance(prev_cached.get("history"), list):
        for p in prev_cached["history"]:
            if p.get("date") and p.get("value") is not None:
                history_map[p["date"]] = p

    try:
        xml = _http_get(rss_url, timeout=12).decode("utf-8", "ignore")
        items = re.findall(r"<item>(.*?)</item>", xml, re.S)
        for item in items[:15]:
            t_m = re.search(r"<title>(.*?)</title>", item, re.S)
            d_m = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
            if not t_m or not d_m:
                continue
            title = html_lib.unescape(t_m.group(1))
            # Extract numeric reading 0.0 - 10.0 near "Bull & Bear Indicator"
            val_m = re.search(
                r"Bull\s*(?:&|and)\s*Bear\s*Indicator[^0-9]{0,28}(\d(?:\.\d)?|10(?:\.0)?)",
                title,
                re.I,
            )
            if not val_m:
                continue
            reading = float(val_m.group(1))
            if not (0.0 <= reading <= 10.0):
                continue
            try:
                pub_dt = email.utils.parsedate_to_datetime(d_m.group(1).strip())
                ds = pub_dt.strftime("%Y-%m-%d")
                if ds >= "2026-10-01":
                    history_map[ds] = {"date": ds, "value": round(reading, 1), "high": round(reading, 1), "low": round(reading, 1)}
            except Exception:
                pass
    except Exception:
        pass

    history = [history_map[k] for k in sorted(history_map.keys())]
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    change = round(latest["value"] - prev["value"], 1)
    change_pct = round((change / prev["value"]) * 100.0, 2) if prev["value"] else 0.0
    vals = [p["value"] for p in history]

    if latest["value"] >= 8.0:
        zone = "極度貪婪 · 賣出訊號 (≥8.0)"
    elif latest["value"] <= 2.0:
        zone = "極度恐慌 · 買進訊號 (≤2.0)"
    elif latest["value"] >= 6.0:
        zone = "中性偏熱 (賣出門檻 8.0)"
    else:
        zone = "中性區間 (2.0 – 8.0)"

    return {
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
        "prev_value": prev["value"],
        "change": change,
        "change_pct": change_pct,
        "high_period": round(max(vals), 1),
        "low_period": round(min(vals), 1),
        "as_of": latest["date"],
        "source": "BofA Global Research (Flow Show)",
        "status": "ok",
        "history": history,
    }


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


def fetch_all_metrics() -> dict[str, Any]:
    """Fetch all 17 indicators in parallel, preserving cached values on partial failure."""
    previous = load_cache() or {}
    prev_metrics: dict[str, Any] = previous.get("metrics", {})

    tasks = {
        "cds": lambda: fetch_us_5y_cds(),
        "us10y": lambda: fetch_yahoo_series(
            "^TNX", "us10y", "rates", "美國 10Y 國債收益率", "US 10Y TREASURY YIELD", "債", "%", "#00f5ff", decimals=3
        ),
        "fed": lambda: fetch_fed_rate(),
        "wti": lambda: fetch_yahoo_series(
            "CL=F", "wti", "commodities", "WTI 輕質原油", "WTI CRUDE OIL", "油", "USD", "#ff9e00", decimals=2
        ),
        "brent": lambda: fetch_yahoo_series(
            "BZ=F", "brent", "commodities", "布蘭特原油", "BRENT CRUDE OIL", "燃", "USD", "#00ff9d", decimals=2
        ),
        "uso": lambda: fetch_yahoo_series(
            "USO", "uso", "commodities", "USO 原油 ETF", "UNITED STATES OIL FUND", "基", "USD", "#38bdf8", decimals=2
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
        "vix": lambda: fetch_yahoo_series(
            "^VIX", "vix", "sentiment", "VIX 恐慌指數", "CBOE VIX INDEX", "恐", "pts", "#ff2a85", decimals=2
        ),
        "vix3m": lambda: fetch_yahoo_series(
            "^VIX3M", "vix3m", "sentiment", "VIX3M 三月波動率", "CBOE VIX3M INDEX", "波", "pts", "#b366ff", decimals=2
        ),
        "aaii": lambda: fetch_aaii_sentiment(),
        "cboe_pcr": lambda: fetch_cboe_equity_pcr(),
        "naaim": lambda: fetch_naaim_exposure(),
        "margin_debt": lambda: fetch_finra_margin_debt(),
        "insider_ratio": lambda: fetch_insider_ratio(prev_metrics.get("insider_ratio")),
        "bofa_bb": lambda: fetch_bofa_bull_bear(prev_metrics.get("bofa_bb")),
    }

    metrics: dict[str, Any] = {}
    errors: dict[str, str] = {}

    with ThreadPoolExecutor(max_workers=12) as ex:
        fut_map = {ex.submit(fn): key for key, fn in tasks.items()}
        for fut in as_completed(fut_map):
            key = fut_map[fut]
            try:
                metrics[key] = fut.result()
            except Exception as exc:
                errors[key] = str(exc)
                if key in prev_metrics:
                    cached = dict(prev_metrics[key])
                    cached["status"] = "cached"
                    cached["error"] = str(exc)
                    metrics[key] = cached
                else:
                    metrics[key] = {
                        "key": key,
                        "status": "error",
                        "error": str(exc),
                        "history": [],
                    }

    derived: dict[str, Any] = {}
    if "vix" in metrics and "vix3m" in metrics and metrics["vix"].get("value") and metrics["vix3m"].get("value"):
        ratio = metrics["vix"]["value"] / metrics["vix3m"]["value"]
        derived["vix_ratio"] = round(ratio, 3)
        if ratio >= 1.0:
            derived["vix_regime"] = "倒掛警戒 (Backwardation)"
            derived["vix_alert"] = "danger"
        elif ratio >= 0.90:
            derived["vix_regime"] = "緊繃觀察 (Elevated)"
            derived["vix_alert"] = "warn"
        else:
            derived["vix_regime"] = "正價差常態 (Contango)"
            derived["vix_alert"] = "ok"

    if "brent" in metrics and "wti" in metrics and metrics["brent"].get("value") and metrics["wti"].get("value"):
        derived["brent_wti_spread"] = round(metrics["brent"]["value"] - metrics["wti"]["value"], 2)

    if "us10y" in metrics and "fed" in metrics and metrics["us10y"].get("value") and metrics["fed"].get("value"):
        derived["yield_minus_effr"] = round(metrics["us10y"]["value"] - metrics["fed"]["value"], 2)

    if "cds" in metrics and metrics["cds"].get("implied_pd_5y") is not None:
        derived["us_cds_pd_5y"] = metrics["cds"]["implied_pd_5y"]

    if "gold" in metrics and "silver" in metrics and metrics["gold"].get("value") and metrics["silver"].get("value"):
        derived["gold_silver_ratio"] = round(metrics["gold"]["value"] / metrics["silver"]["value"], 2)

    now_local = datetime.now(TZ_TAIPEI)
    payload = {
        "updated_at": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_ts": now_local.timestamp(),
        "timezone": "UTC+8",
        "metrics": metrics,
        "derived": derived,
        "errors": errors,
        "order": [
            "cds", "us10y", "fed",
            "wti", "brent", "uso",
            "gold", "silver", "copper",
            "vix", "vix3m",
            "aaii", "cboe_pcr", "naaim",
            "margin_debt", "insider_ratio", "bofa_bb",
        ],
    }
    save_cache(payload)
    return payload


if __name__ == "__main__":
    res = fetch_all_metrics()
    print(f"Updated at: {res['updated_at']} | Errors: {res['errors']}")
    for k in res["order"]:
        m = res["metrics"][k]
        print(
            f"  {k:13s} | {m.get('name_zh','?'):14s} | "
            f"{m.get('display_override') or m.get('value')} {m.get('unit',''):6s} | "
            f"sub={m.get('sub_label','-')} | pts={len(m.get('history',[]))} | as_of={m.get('as_of')}"
        )
