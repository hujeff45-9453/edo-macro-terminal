"""S&P 500 equal-weight breadth: % of constituents above their 50-day MA.

Constituent list: Wikipedia "List of S&P 500 companies", cached weekly in
data/sp500_tickers.json (Yahoo symbols: BRK.B -> BRK-B).

Prices: Yahoo Finance chart API, 1y daily closes, concurrent with modest
rate limiting. The series refreshes once per US trading day after the close.
If fewer than MIN_OK constituents succeed, the previous breadth series is
retained and labeled with its data date — the dashboard build never fails.
"""

from __future__ import annotations

import json
import random
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from refresh_plan import last_published_trading_day, to_et

DATA_DIR = Path(__file__).parent / "data"
TICKERS_FILE = DATA_DIR / "sp500_tickers.json"
HISTORY_FILE = DATA_DIR / "breadth_history.json"
SNAPSHOT_FILE = DATA_DIR / "breadth_snapshot.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
_YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
MIN_OK = 480
SMA_FAST = 50
SMA_SLOW = 200
TICKER_MAX_AGE_DAYS = 7
NOTE_ZH = (
    "等權計算，每檔成分股權重相同；權值集中時會和指數走勢脫鉤。參考區間為經驗值。"
)
NOTE_EN = (
    "Equal-weighted across constituents; can diverge from the cap-weighted index "
    "when leadership is concentrated. Bands are rules of thumb."
)


def yahoo_symbol(symbol: str) -> str:
    text = str(symbol or "").strip().upper()
    text = text.replace(".", "-")
    return text


def status_band(pct: float) -> tuple[str, str, str]:
    """Return (band_key, zh, en)."""
    if pct < 20:
        return "oversold", "超賣", "Oversold"
    if pct < 50:
        return "weak", "偏弱", "Weak"
    if pct < 70:
        return "healthy", "健康", "Healthy"
    if pct <= 80:
        return "strong", "偏強", "Strong"
    return "overheated", "過熱", "Overheated"


def band_color(band: str) -> str:
    return {
        "oversold": "#38bdf8",
        "weak": "#ffb800",
        "healthy": "#00ff9d",
        "strong": "#00f5ff",
        "overheated": "#ff2a85",
    }.get(band, "#00f5ff")


def sma(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    chunk = values[-window:]
    return sum(chunk) / float(window)


def pct_above_ma(
    closes_by_ticker: dict[str, list[tuple[str, float]]],
    day: str,
    window: int,
) -> tuple[float | None, int]:
    """Equal-weight % of names with close > SMA(window) on ``day``."""
    above = 0
    valid = 0
    for series in closes_by_ticker.values():
        # Build contiguous history up to day.
        hist = [v for d, v in series if d <= day]
        if len(hist) < window:
            continue
        # Require the last bar to be this day (or the latest available <= day
        # that matches the calendar day when the ticker traded).
        last_day = None
        for d, _v in series:
            if d <= day:
                last_day = d
            else:
                break
        if last_day is None:
            continue
        # Only count if the ticker has a print on this day (or previous if
        # we're aligning on an index calendar — prefer exact day match).
        day_map = {d: v for d, v in series}
        if day not in day_map:
            continue
        mean = sma(hist, window)
        if mean is None:
            continue
        valid += 1
        if day_map[day] > mean:
            above += 1
    if valid <= 0:
        return None, 0
    return round(above / valid * 100.0, 2), valid


def divergence_active(spx_close: float, spx_year_high: float, pct_50: float) -> bool:
    if spx_year_high <= 0:
        return False
    near_high = spx_close >= spx_year_high * 0.97
    return bool(near_high and pct_50 < 40.0)


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _http_get(url: str, timeout: int = 20, extra_headers: dict[str, str] | None = None) -> bytes:
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    attempts = 3
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts - 1:
                break
            delay = 0.6 * (2 ** attempt) + random.uniform(0, 0.25)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def parse_sp500_tickers_from_html(html: str) -> list[str]:
    """Extract symbols from the first constituents table on the Wikipedia page."""
    # Prefer the constituents table; Wikipedia may serve classic or Parsoid HTML
    # where <th> wraps an <a>Ticker symbol</a> link instead of bare "Symbol".
    tables = re.findall(r"<table[^>]*>(.*?)</table>", html, re.S | re.I)
    tickers: list[str] = []
    for table in tables:
        header_text = re.sub(r"<[^>]+>", " ", table[:4000])
        if "Symbol" not in header_text and "Ticker" not in header_text:
            continue
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S | re.I):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)
            if not cells:
                continue
            text = re.sub(r"<[^>]+>", "", cells[0])
            text = html_unescape(text).strip()
            if not text or text.lower() in {"symbol", "ticker", "ticker symbol"}:
                continue
            # Skip footnote markers.
            text = re.sub(r"\[.*?\]", "", text).strip()
            if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,7}", text):
                tickers.append(yahoo_symbol(text))
        if len(tickers) >= 400:
            break
    # Deduplicate preserving order.
    seen: set[str] = set()
    out: list[str] = []
    for t in tickers:
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def html_unescape(text: str) -> str:
    return (
        text.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&nbsp;", " ")
    )


def load_cached_tickers(now: datetime | None = None) -> list[str] | None:
    raw = _load_json(TICKERS_FILE)
    if not isinstance(raw, dict):
        return None
    fetched = str(raw.get("fetched_at") or "")[:10]
    tickers = raw.get("tickers")
    if not isinstance(tickers, list) or len(tickers) < 400:
        return None
    ref = (now or datetime.now(timezone.utc)).date()
    try:
        age = (ref - date.fromisoformat(fetched)).days
    except ValueError:
        age = 99
    if age > TICKER_MAX_AGE_DAYS:
        return None
    return [yahoo_symbol(t) for t in tickers if t]


def save_tickers(tickers: list[str], fetched_at: date | None = None) -> None:
    day = (fetched_at or datetime.now(timezone.utc).date()).isoformat()
    _save_json(TICKERS_FILE, {"fetched_at": day, "tickers": tickers, "count": len(tickers)})


def fetch_sp500_tickers(*, force: bool = False, now: datetime | None = None) -> list[str]:
    if not force:
        cached = load_cached_tickers(now)
        if cached:
            return cached
    html = _http_get(
        WIKI_URL,
        timeout=30,
        extra_headers={"Accept": "text/html", "Referer": "https://en.wikipedia.org/"},
    ).decode("utf-8", "ignore")
    tickers = parse_sp500_tickers_from_html(html)
    if len(tickers) < 400:
        # Fall back to stale cache if Wikipedia parse failed.
        raw = _load_json(TICKERS_FILE)
        if isinstance(raw, dict) and isinstance(raw.get("tickers"), list) and len(raw["tickers"]) >= 400:
            return [yahoo_symbol(t) for t in raw["tickers"] if t]
        raise ValueError(f"Wikipedia S&P 500 parse returned {len(tickers)} tickers")
    save_tickers(tickers, (now or datetime.now(timezone.utc)).date())
    return tickers


def _yahoo_chart_closes(symbol: str, timeout: int = 18) -> list[tuple[str, float]]:
    encoded = urllib.parse.quote(symbol, safe="")
    path = f"/v8/finance/chart/{encoded}?range=1y&interval=1d&events=history&includeAdjustedClose=true"
    last_exc: Exception | None = None
    for host in _YAHOO_HOSTS:
        url = f"https://{host}{path}"
        try:
            raw = json.loads(_http_get(url, timeout=timeout).decode("utf-8"))
            result = ((raw.get("chart") or {}).get("result") or [None])[0]
            if not result:
                raise ValueError("empty chart result")
            timestamps = result.get("timestamp") or []
            quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
            closes = quote.get("close") or []
            out: list[tuple[str, float]] = []
            for ts, close in zip(timestamps, closes):
                if ts is None or close is None:
                    continue
                day = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
                out.append((day, float(close)))
            if len(out) < SMA_FAST:
                raise ValueError(f"insufficient history for {symbol}: {len(out)}")
            return out
        except Exception as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def fetch_many_closes(
    tickers: list[str],
    *,
    max_workers: int = 8,
    deadline_s: float = 120.0,
) -> dict[str, list[tuple[str, float]]]:
    out: dict[str, list[tuple[str, float]]] = {}
    deadline = time.monotonic() + deadline_s
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(_yahoo_chart_closes, t): t for t in tickers}
        for fut in as_completed(futs):
            if time.monotonic() > deadline:
                break
            sym = futs[fut]
            try:
                out[sym] = fut.result()
            except Exception:
                continue
            # Soft rate limit between completions.
            time.sleep(0.03)
    return out


def trading_days_union(closes_by_ticker: dict[str, list[tuple[str, float]]]) -> list[str]:
    counts: dict[str, int] = {}
    for series in closes_by_ticker.values():
        for day, _ in series:
            counts[day] = counts.get(day, 0) + 1
    # Require broad participation so early IPO gaps don't dominate.
    n = len(closes_by_ticker)
    threshold = max(1, int(0.6 * n))
    days = sorted(d for d, c in counts.items() if c >= threshold)
    return days


def build_breadth_series(
    closes_by_ticker: dict[str, list[tuple[str, float]]],
    spx_closes: list[tuple[str, float]] | None = None,
    *,
    min_valid_day: int = 350,
) -> list[dict[str, Any]]:
    days = trading_days_union(closes_by_ticker)
    spx_map = {d: v for d, v in (spx_closes or [])}
    rows: list[dict[str, Any]] = []
    for day in days:
        pct50, n50 = pct_above_ma(closes_by_ticker, day, SMA_FAST)
        if pct50 is None or n50 < min_valid_day:
            continue
        pct200, _n200 = pct_above_ma(closes_by_ticker, day, SMA_SLOW)
        spx = spx_map.get(day)
        rows.append({
            "date": day,
            "pct_above_50": pct50,
            "pct_above_200": pct200,
            "valid_count": n50,
            "spx": spx,
            "value": pct50,
            "high": pct50,
            "low": pct50,
        })
    return rows


def _already_fresh(metric: dict[str, Any] | None, now: datetime) -> bool:
    if not isinstance(metric, dict) or metric.get("status") == "error":
        return False
    as_of = str(metric.get("as_of") or "")[:10]
    if not as_of:
        return False
    target = last_published_trading_day(now, 18, 0).isoformat()
    return as_of == target


def _retain_previous(prev: dict[str, Any] | None, reason: str) -> dict[str, Any]:
    if isinstance(prev, dict) and prev.get("value") is not None and str(prev.get("status")) != "error":
        kept = dict(prev)
        kept["status"] = "ok"
        kept["stale_retained"] = True
        kept["retain_reason"] = reason
        kept["data_date"] = kept.get("data_date") or kept.get("as_of")
        return kept
    snap = _load_json(SNAPSHOT_FILE)
    if isinstance(snap, dict) and snap.get("value") is not None:
        kept = dict(snap)
        kept["status"] = "ok"
        kept["stale_retained"] = True
        kept["retain_reason"] = reason
        kept["data_date"] = kept.get("data_date") or kept.get("as_of")
        return kept
    hist = _load_json(HISTORY_FILE)
    if isinstance(hist, list) and hist:
        return _metric_from_history(hist, source="cached breadth history", reason=reason)
    raise ValueError(reason)


def _metric_from_history(
    history: list[dict[str, Any]],
    *,
    source: str,
    reason: str | None = None,
) -> dict[str, Any]:
    if not history:
        raise ValueError("empty breadth history")
    latest = history[-1]
    prev = history[-2] if len(history) >= 2 else latest
    pct = float(latest["pct_above_50"])
    prev_pct = float(prev["pct_above_50"])
    delta = round(pct - prev_pct, 2)
    band, band_zh, band_en = status_band(pct)
    spx_vals = [float(r["spx"]) for r in history if r.get("spx") is not None]
    spx_close = float(latest["spx"]) if latest.get("spx") is not None else None
    year_high = max(spx_vals) if spx_vals else None
    diverges = bool(
        spx_close is not None
        and year_high is not None
        and divergence_active(spx_close, year_high, pct)
    )
    pct200 = latest.get("pct_above_200")
    vals = [float(r["pct_above_50"]) for r in history]
    metric = {
        "key": "spx_breadth_50",
        "category": "sentiment",
        "symbol": "SPX50DMA",
        "name_zh": "S&P 500 站上 50 日均線比例",
        "name_en": "S&P 500 % ABOVE 50-DAY MA",
        "kanji": "廣",
        "unit": "%",
        "decimals": 1,
        "color": band_color(band),
        "value": pct,
        "display_override": f"{pct:.1f}%",
        "prev_value": prev_pct,
        "change": delta,
        "change_pct": delta,
        "delta_unit": "pp",
        "high_period": round(max(vals), 2),
        "low_period": round(min(vals), 2),
        "as_of": latest["date"],
        "data_date": latest["date"],
        "source": source,
        "status": "ok",
        "chart_style": "long",
        "sub_label": band_zh,
        "sub_label_en": band_en,
        "band": band,
        "band_zh": band_zh,
        "band_en": band_en,
        "pct_above_200": pct200,
        "valid_count": latest.get("valid_count"),
        "spx": spx_close,
        "spx_year_high": year_high,
        "divergence": diverges,
        "divergence_zh": "指數近高但廣度偏弱" if diverges else "",
        "divergence_en": "Index near highs while breadth is weak" if diverges else "",
        "note_zh": NOTE_ZH,
        "note_en": NOTE_EN,
        "history": history,
    }
    if reason:
        metric["stale_retained"] = True
        metric["retain_reason"] = reason
    return metric


def fetch_spx_breadth(prev_cached: dict[str, Any] | None = None) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    if _already_fresh(prev_cached, now):
        return dict(prev_cached)  # type: ignore[arg-type]
    snap = _load_json(SNAPSHOT_FILE)
    if isinstance(snap, dict) and _already_fresh(snap, now):
        return dict(snap)

    def _fail(msg: str) -> dict[str, Any]:
        if isinstance(prev_cached, dict) and prev_cached.get("value") is not None:
            raise ValueError(msg)
        return _retain_previous(None, msg)

    try:
        tickers = fetch_sp500_tickers(now=now)
    except Exception as exc:
        return _fail(f"ticker list: {exc}")

    try:
        closes = fetch_many_closes(tickers, max_workers=8, deadline_s=130.0)
        if len(closes) < MIN_OK:
            return _fail(f"only {len(closes)}/{len(tickers)} constituents fetched (<{MIN_OK})")
        try:
            spx = _yahoo_chart_closes("^GSPC")
        except Exception:
            spx = []
        history = build_breadth_series(closes, spx)
        if len(history) < 10:
            return _fail(f"breadth history too short ({len(history)})")
        tip = history[-1]
        if int(tip.get("valid_count") or 0) < MIN_OK:
            return _fail(f"latest day valid_count={tip.get('valid_count')} (<{MIN_OK})")
        _save_json(HISTORY_FILE, history)
        metric = _metric_from_history(
            history,
            source="Yahoo Finance / S&P 500 Constituents",
        )
        _save_json(SNAPSHOT_FILE, metric)
        return metric
    except ValueError:
        raise
    except Exception as exc:
        return _fail(str(exc))
