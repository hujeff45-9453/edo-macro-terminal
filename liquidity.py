"""Dollar-liquidity series and the 0–100 composite.

Free sources only. FRED graph CSV needs no API key (omit the browser
User-Agent or the download stalls). When FRED returns 403, the same
series is read from ALFRED's graph CSV. The Treasury General Account is the
Daily Treasury Statement on fiscaldata.treasury.gov, also keyless.

Net liquidity ($ billions) = WALCL − TGA − ON RRP.
WALCL and reserve balances are the Wednesday H.4.1 levels, carried forward
onto the business-day calendar. TGA prefers the daily statement and falls
back to weekly WTREGEN. ON RRP and the Standing Repo Facility are daily.

Composite (also written on the page, both languages):

Each input is a z-score over the last ``Z_WINDOW`` business days (about one
year). The sign makes "more liquidity" positive:

  + net liquidity, 4-week change     30%
  + reserve balances (level)         15%
  − SOFR−IORB spread (already on sr3) 25%
  − Standing Repo Facility usage      5%
  − high-yield OAS                   15%
  − Chicago Fed NFCI                 10%

``score = clip(50 + Z_SCALE * weighted_z, 0, 100)`` with ``Z_SCALE = 20``.
A weighted z of 0 is 50. Half a standard deviation either way is the edge of
the neutral band: ≥60 easy, 40–60 neutral, <40 tight. A missing input is
dropped and the remaining weights are scaled so they still sum to 1.
Weekly prints are held flat between release dates. There is no intraday value.
"""

from __future__ import annotations

import email.utils
import json
import math
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any

Z_WINDOW = 252
Z_SCALE = 20.0
OBS_1W = 5
OBS_4W = 20
LOOKBACK_DAYS = 1100

# (input name, nominal weight, sign, metric key the card uses)
COMPONENTS: tuple[tuple[str, float, int, str], ...] = (
    ("net_liq_4w", 0.30, 1, "net_liq"),
    ("reserves", 0.15, 1, "reserves"),
    ("sr3", 0.25, -1, "sr3"),
    ("srf", 0.05, -1, "srf"),
    ("hy_oas", 0.15, -1, "hy_oas"),
    ("nfci", 0.10, -1, "nfci"),
)

_FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_ALFRED = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
_DTS = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
    "v1/accounting/dts/operating_cash_balance"
)
_MILLIONS = {"WALCL", "WTREGEN", "WRESBAL"}
_BILLIONS = {"RRPONTSYD", "RPONTSYD"}

METHOD_ZH = (
    "流動性綜合指數衡量系統裡可供風險資產使用的美元流動性。分數越高，通常越支撐股市，尤其是那斯達克。"
    "每個分項先取近 252 個交易日的 z 分數，再把流動性越多定為正：淨流動性四周變化 +30%、準備金水位 +15%、"
    "SOFR−IORB 利差 −25%、常備回購 SRF −5%、高收益債 OAS −15%、芝加哥聯準 NFCI −10%。"
    "加權 z 換成 0–100：50 + 20×z，並限制在 0 到 100。50 是中性；≥60 偏寬鬆（綠）、40–60 中性（琥珀）、<40 偏緊（紅）。"
    "H.4.1 每週四下午公布總資產與準備金，FRED 常再晚數小時到一天，沒有盤中值。"
    "TGA 用財政部每日對帳單，逆回購與 SRF 為日頻，高收益利差通常晚一個交易日，NFCI 每週三公布上一週。"
    "SOFR−IORB 是其中最及時的市場價格訊號。缺一個來源時，其餘權重按比例放大。"
    "週頻資料在兩次公布之間沿用上一筆。"
)
METHOD_EN = (
    "The liquidity composite measures dollar liquidity available to risk assets. "
    "A higher score tends to support equities, especially the Nasdaq. "
    "Each input is a z-score over the last 252 trading days, signed so easier liquidity is positive: "
    "4-week change in net liquidity +30%, reserve balances +15%, SOFR-IORB -25%, "
    "Standing Repo Facility usage -5%, high-yield OAS -15%, Chicago Fed NFCI -10%. "
    "The weighted z-score maps to 0-100 as 50 + 20 x z, clipped to 0-100. "
    "Fifty is neutral. 60 and above is easy (green), 40-60 is neutral (amber), and below 40 is tight (red). "
    "H.4.1 prints total assets and reserves on Thursday afternoon; FRED often follows hours to a day later, "
    "and there is no intraday print. TGA is the Treasury daily statement, ON RRP and SRF are daily, "
    "high-yield OAS usually lags one session, and NFCI is released Wednesday for the prior week. "
    "SOFR-IORB is the most timely market-price signal in the set. "
    "A missing input is dropped and the other weights are scaled to 1. "
    "Weekly prints are carried forward until the next release."
)


def score_from_z(weighted_z: float) -> float:
    raw = 50.0 + Z_SCALE * weighted_z
    return round(min(100.0, max(0.0, raw)), 1)


def band_of(score: float) -> str:
    if score >= 60.0:
        return "loose"
    if score < 40.0:
        return "tight"
    return "neutral"


def money_label(billions: float) -> str:
    if abs(billions) >= 1000.0:
        return f"${billions / 1000.0:.2f}T"
    if abs(billions) >= 10.0:
        return f"${billions:.0f}B"
    return f"${billions:.2f}B"


def parse_tga_rows(rows: list[dict[str, Any]]) -> list[tuple[str, float]]:
    """Closing TGA in $ billions. The DTS file leaves close_today_bal null and
    puts the closing balance on open_today_bal for that account row."""
    out: list[tuple[str, float]] = []
    for row in rows:
        account = str(row.get("account_type") or "")
        if account and "Closing Balance" not in account:
            continue
        raw = row.get("close_today_bal")
        if raw in (None, "", "null"):
            raw = row.get("open_today_bal")
        if raw in (None, "", "null"):
            continue
        try:
            out.append((str(row["record_date"])[:10], float(raw) / 1000.0))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort()
    return out


def fred_points_to_billions(series_id: str, points: list[tuple[str, float]]) -> list[tuple[str, float]]:
    if not points:
        raise ValueError(f"{series_id} had no observations")
    median = sorted(v for _, v in points)[len(points) // 2]
    if series_id in _MILLIONS:
        if median < 100_000:
            raise ValueError(f"{series_id} magnitude {median:.0f} is not millions of dollars")
        return [(d, v / 1000.0) for d, v in points]
    if series_id in _BILLIONS:
        if median > 100_000:
            raise ValueError(f"{series_id} magnitude {median:.0f} is not billions of dollars")
        return list(points)
    raise ValueError(f"no unit rule for {series_id}")


def _retry_after_seconds(header_val: str | None) -> float | None:
    if not header_val:
        return None
    text = header_val.strip()
    try:
        return max(0.0, min(float(text), 15.0))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, min((dt - datetime.now(timezone.utc)).total_seconds(), 15.0))
    except Exception:
        return None


def _http_get(url: str, timeout: int = 40, attempts: int = 4) -> bytes:
    # No browser User-Agent: FRED and ALFRED stall on one. urllib's default is fine.
    # A single 404 from fredgraph.csv dropped WALCL on the first Pages deploy
    # while the same URL answered 200 a minute later, so retry the blip.
    # HTTP 403 is an Akamai deny, not a blip: fail immediately so the caller
    # can switch hosts instead of burning the refresh deadline.
    last: Exception | None = None
    for attempt in range(attempts):
        delay: float | None = None
        try:
            req = urllib.request.Request(url, headers={})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (404, 408, 429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
            delay = _retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
            if attempt == attempts - 1:
                raise
        if delay is None:
            base = 0.8 * (2 ** attempt)
            delay = base + random.uniform(0.0, 0.35 * base)
        time.sleep(delay)
    if last is not None:
        raise last
    raise RuntimeError(f"no response for {url}")


def parse_fred_graph_csv(text: str, series_id: str) -> list[tuple[str, float]]:
    """Parse a FRED or ALFRED graph CSV.

    FRED headers are ``observation_date,SERIES``. ALFRED appends the vintage:
    ``observation_date,SERIES_YYYYMMDD``. Access-denied HTML is rejected.
    """
    raw = (text or "").lstrip()
    if not raw or raw[:15].upper().startswith("<!DOCTYPE") or raw[:6].upper().startswith("<HTML"):
        raise ValueError(f"{series_id} CSV was an HTML error page")
    lines = raw.splitlines()
    if len(lines) < 2:
        raise ValueError(f"{series_id} CSV had no observations")
    header = [part.strip() for part in lines[0].split(",")]
    if len(header) < 2:
        raise ValueError(f"{series_id} CSV header was incomplete")
    value_col = header[1]
    sid = str(series_id).strip().upper()
    col = value_col.upper()
    if col != sid and not col.startswith(sid + "_"):
        date_col = header[0].lower()
        if date_col not in {"observation_date", "date"}:
            raise ValueError(f"{series_id} CSV header {value_col!r} did not match the series")
    points: list[tuple[str, float]] = []
    for line in lines[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        day = parts[0].strip()
        raw_val = parts[1].strip()
        if not day or not raw_val or raw_val == ".":
            continue
        try:
            points.append((day, float(raw_val)))
        except ValueError:
            continue
    points.sort()
    if not points:
        raise ValueError(f"{series_id} returned no rows")
    return points


def fred_series_points(series_id: str, start: str) -> tuple[list[tuple[str, float]], str]:
    """Observations from FRED graph CSV, then ALFRED if FRED is blocked.

    Returns ``(points, origin)`` where origin is ``fred`` or ``alfred``.
    Browser User-Agent is omitted on both hosts.
    """
    query = f"id={urllib.parse.quote(series_id)}&cosd={urllib.parse.quote(start)}"
    errors: list[str] = []
    for origin, base, timeout in (
        ("fred", _FRED, 20),
        ("alfred", _ALFRED, 40),
    ):
        url = f"{base}?{query}"
        try:
            text = _http_get(url, timeout=timeout, attempts=2 if origin == "fred" else 4).decode(
                "utf-8-sig", "ignore"
            )
            points = parse_fred_graph_csv(text, series_id)
            return points, origin
        except Exception as exc:
            errors.append(f"{origin}: {exc}")
    raise ValueError(f"{series_id} unavailable ({'; '.join(errors)})")


def _fred_csv(series_id: str, start: str) -> list[tuple[str, float]]:
    points, _origin = fred_series_points(series_id, start)
    return points


def _fred_csv_with_origin(series_id: str, start: str) -> tuple[list[tuple[str, float]], str]:
    return fred_series_points(series_id, start)


def _lookback_start() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=LOOKBACK_DAYS)).isoformat()


def _dts_tga(start: str) -> list[tuple[str, float]]:
    filt = urllib.parse.quote(
        f"account_type:eq:Treasury General Account (TGA) Closing Balance,record_date:gte:{start}",
        safe=":,",
    )
    url = (
        f"{_DTS}?fields=record_date,account_type,open_today_bal,close_today_bal"
        f"&filter={filt}&sort=record_date&page[size]=10000"
    )
    by_date: dict[str, float] = {}
    for _ in range(6):
        payload = json.loads(_http_get(url).decode("utf-8"))
        for day, value in parse_tga_rows(payload.get("data") or []):
            by_date[day] = value
        nxt = (payload.get("links") or {}).get("next")
        if not nxt:
            break
        url = nxt if str(nxt).startswith("http") else "https://api.fiscaldata.treasury.gov" + str(nxt)
    if len(by_date) < 100:
        raise ValueError(f"DTS TGA returned {len(by_date)} rows")
    return sorted(by_date.items())


def _history(points: list[tuple[str, float]], decimals: int) -> list[dict[str, Any]]:
    history = []
    for day, value in points:
        rounded = round(value, decimals)
        history.append({"date": day, "value": rounded, "high": rounded, "low": rounded})
    return history


def _span_days(history: list[dict[str, Any]]) -> int:
    if len(history) < 2:
        return 0
    start = datetime.strptime(history[0]["date"], "%Y-%m-%d").date()
    end = datetime.strptime(history[-1]["date"], "%Y-%m-%d").date()
    return (end - start).days


def _level_metric(
    *,
    key: str,
    points: list[tuple[str, float]],
    decimals: int,
    name_zh: str,
    name_en: str,
    kanji: str,
    color: str,
    source: str,
    symbol: str,
    unit: str,
    liquidity_sign: int,
    display: str | None = None,
    delta_unit: str | None = None,
    sub_label: str | None = None,
    sub_label_en: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    history = _history(points, decimals)
    if _span_days(history) < 365:
        raise ValueError(f"{key} history spans {_span_days(history)} days, wanted at least 1 year")
    last = history[-1]["value"]
    prev = history[-2]["value"]
    change = round(last - prev, decimals)
    base = prev if prev else None
    vals = [row["value"] for row in history]
    metric: dict[str, Any] = {
        "key": key,
        "category": "liquidity",
        "symbol": symbol,
        "name_zh": name_zh,
        "name_en": name_en,
        "kanji": kanji,
        "unit": unit,
        "decimals": decimals,
        "color": color,
        "value": last,
        "prev_value": prev,
        "change": change,
        "change_pct": round((change / base) * 100.0, 2) if base else 0.0,
        "high_period": round(max(vals), decimals),
        "low_period": round(min(vals), decimals),
        "as_of": history[-1]["date"],
        "source": source,
        "status": "ok",
        "chart_style": "long",
        "liquidity_sign": liquidity_sign,
        "history": history,
    }
    if display:
        metric["display_override"] = display
    if delta_unit:
        metric["delta_unit"] = delta_unit
    if sub_label:
        metric["sub_label"] = sub_label
    if sub_label_en:
        metric["sub_label_en"] = sub_label_en
    if extra:
        metric.update(extra)
    return metric


def _money_metric(key: str, points: list[tuple[str, float]], **kwargs: Any) -> dict[str, Any]:
    last = points[-1][1]
    decimals = 2 if abs(last) < 100 else 1
    return _level_metric(
        key=key,
        points=points,
        decimals=decimals,
        unit="$B",
        display=money_label(last),
        delta_unit="$B",
        **kwargs,
    )


def _origin_source(origin: str, fred_label: str, alfred_label: str) -> tuple[str, dict[str, Any] | None]:
    if origin == "alfred":
        return alfred_label, {"fallback": "alfred"}
    return fred_label, None


def fetch_walcl() -> dict[str, Any]:
    start = _lookback_start()
    raw, origin = _fred_csv_with_origin("WALCL", start)
    points = fred_points_to_billions("WALCL", raw)
    source, extra = _origin_source(
        origin,
        "FRED WALCL (H.4.1 total assets, Wednesday level)",
        "ALFRED WALCL (H.4.1 total assets, FRED CSV fallback)",
    )
    return _money_metric(
        "walcl", points,
        name_zh="聯準總資產", name_en="FED TOTAL ASSETS", kanji="產",
        color="#00f5ff", symbol="WALCL", liquidity_sign=1,
        source=source,
        extra=extra,
    )


def fetch_tga() -> dict[str, Any]:
    start = _lookback_start()
    source = "Treasury Daily Treasury Statement, TGA closing balance"
    extra: dict[str, Any] | None = None
    try:
        points = _dts_tga(start)
    except Exception as exc:
        raw, origin = _fred_csv_with_origin("WTREGEN", start)
        points = fred_points_to_billions("WTREGEN", raw)
        host = "ALFRED" if origin == "alfred" else "FRED"
        source = f"{host} WTREGEN weekly TGA (fallback: {exc})"
        extra = {"fallback": "alfred_wtregen" if origin == "alfred" else "fred_wtregen"}
    return _money_metric(
        "tga", points,
        name_zh="財政部現金 TGA", name_en="TREASURY TGA", kanji="庫",
        color="#ffb800", symbol="TGA", liquidity_sign=-1,
        source=source,
        extra=extra,
    )


def fetch_rrp() -> dict[str, Any]:
    start = _lookback_start()
    raw, origin = _fred_csv_with_origin("RRPONTSYD", start)
    points = fred_points_to_billions("RRPONTSYD", raw)
    source, extra = _origin_source(
        origin,
        "FRED RRPONTSYD (overnight reverse repo, $ billions)",
        "ALFRED RRPONTSYD (overnight reverse repo, FRED CSV fallback)",
    )
    return _money_metric(
        "rrp", points,
        name_zh="隔夜逆回購", name_en="ON RRP", kanji="逆",
        color="#38bdf8", symbol="RRPONTSYD", liquidity_sign=-1,
        source=source,
        extra=extra,
    )


def fetch_reserves() -> dict[str, Any]:
    start = _lookback_start()
    raw, origin = _fred_csv_with_origin("WRESBAL", start)
    points = fred_points_to_billions("WRESBAL", raw)
    source, extra = _origin_source(
        origin,
        "FRED WRESBAL (reserve balances with Federal Reserve Banks)",
        "ALFRED WRESBAL (reserve balances, FRED CSV fallback)",
    )
    return _money_metric(
        "reserves", points,
        name_zh="準備金餘額", name_en="RESERVE BALANCES", kanji="儲",
        color="#00ff9d", symbol="WRESBAL", liquidity_sign=1,
        source=source,
        extra=extra,
    )


def fetch_srf() -> dict[str, Any]:
    start = _lookback_start()
    raw, origin = _fred_csv_with_origin("RPONTSYD", start)
    points = fred_points_to_billions("RPONTSYD", raw)
    source, extra = _origin_source(
        origin,
        "FRED RPONTSYD (Standing Repo Facility takeup, $ billions)",
        "ALFRED RPONTSYD (Standing Repo Facility takeup, FRED CSV fallback)",
    )
    return _money_metric(
        "srf", points,
        name_zh="常備回購 SRF", name_en="STANDING REPO", kanji="回",
        color="#ff6b35", symbol="RPONTSYD", liquidity_sign=-1,
        source=source,
        extra=extra,
    )


def fetch_hy_oas() -> dict[str, Any]:
    start = _lookback_start()
    points, origin = _fred_csv_with_origin("BAMLH0A0HYM2", start)
    source, extra = _origin_source(
        origin,
        "FRED BAMLH0A0HYM2 (ICE BofA US high-yield OAS)",
        "ALFRED BAMLH0A0HYM2 (ICE BofA US high-yield OAS, FRED CSV fallback)",
    )
    return _level_metric(
        key="hy_oas", points=points, decimals=2, unit="%",
        name_zh="高收益債 OAS", name_en="HY OAS", kanji="債",
        color="#ff2a85", symbol="BAMLH0A0HYM2", liquidity_sign=-1,
        source=source,
        delta_unit="pp",
        extra=extra,
    )


def fetch_nfci() -> dict[str, Any]:
    start = _lookback_start()
    points, origin = _fred_csv_with_origin("NFCI", start)
    source, extra = _origin_source(
        origin,
        "FRED NFCI (Chicago Fed National Financial Conditions Index)",
        "ALFRED NFCI (Chicago Fed National Financial Conditions Index, FRED CSV fallback)",
    )
    return _level_metric(
        key="nfci", points=points, decimals=3, unit="idx",
        name_zh="金融狀況 NFCI", name_en="CHICAGO FED NFCI", kanji="況",
        color="#b366ff", symbol="NFCI", liquidity_sign=-1,
        source=source,
        delta_unit="pt",
        extra=extra,
    )


def _series_of(metric: dict[str, Any] | None) -> list[tuple[str, float]]:
    if not metric or metric.get("status") == "error":
        return []
    out: list[tuple[str, float]] = []
    for row in metric.get("history") or []:
        day = str(row.get("date") or "")[:10]
        value = row.get("value")
        if not day or value is None:
            continue
        try:
            out.append((day, float(value)))
        except (TypeError, ValueError):
            continue
    out.sort()
    return out


def _ffill(dates: list[str], points: list[tuple[str, float]]) -> list[float | None]:
    if not points:
        return [None] * len(dates)
    pts = sorted(points)
    idx = 0
    last: float | None = None
    out: list[float | None] = []
    for day in dates:
        while idx < len(pts) and pts[idx][0] <= day:
            last = pts[idx][1]
            idx += 1
        out.append(last if last is not None and pts[0][0] <= day else None)
    return out


def _rolling_z(values: list[float | None], window: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    buf: list[float] = []
    for i, value in enumerate(values):
        if value is None:
            continue
        buf.append(value)
        if len(buf) > window:
            buf.pop(0)
        if len(buf) < window:
            continue
        mean = sum(buf) / window
        var = sum((x - mean) ** 2 for x in buf) / (window - 1)
        sd = math.sqrt(var)
        out[i] = 0.0 if sd < 1e-12 else (value - mean) / sd
    return out


def _spine(series: dict[str, list[tuple[str, float]]]) -> list[str]:
    for key in ("rrp", "hy_oas", "sr3", "tga", "walcl"):
        points = series.get(key) or []
        if len(points) >= OBS_4W + 2:
            return [day for day, _ in sorted(points)]
    return []


def build_composite(
    series: dict[str, list[tuple[str, float]]],
    window: int = Z_WINDOW,
) -> dict[str, Any] | None:
    """Align inputs on a business-day spine and score each date.

    ``series`` values are already in card units: $ billions, basis points,
    OAS percent, or the NFCI index. Returns None when net liquidity cannot
    be built.
    """
    dates = _spine(series)
    if len(dates) < OBS_4W + 2:
        return None
    walcl = _ffill(dates, series.get("walcl") or [])
    tga = _ffill(dates, series.get("tga") or [])
    rrp = _ffill(dates, series.get("rrp") or [])
    net: list[float | None] = []
    for i in range(len(dates)):
        if walcl[i] is None or tga[i] is None or rrp[i] is None:
            net.append(None)
        else:
            net.append(walcl[i] - tga[i] - rrp[i])
    if not any(v is not None for v in net):
        return None

    change_4w: list[float | None] = [None] * len(dates)
    change_1w: list[float | None] = [None] * len(dates)
    for i, value in enumerate(net):
        if value is None:
            continue
        j4 = i - OBS_4W
        j1 = i - OBS_1W
        if j4 >= 0 and net[j4] is not None:
            change_4w[i] = value - net[j4]
        if j1 >= 0 and net[j1] is not None:
            change_1w[i] = value - net[j1]

    aligned = {
        "net_liq_4w": change_4w,
        "reserves": _ffill(dates, series.get("reserves") or []),
        "sr3": _ffill(dates, series.get("sr3") or []),
        "srf": _ffill(dates, series.get("srf") or []),
        "hy_oas": _ffill(dates, series.get("hy_oas") or []),
        "nfci": _ffill(dates, series.get("nfci") or []),
    }
    usable = []
    z_by_input: dict[str, list[float | None]] = {}
    for name, _weight, _sign, _key in COMPONENTS:
        column = aligned[name]
        if sum(v is not None for v in column) < window:
            continue
        usable.append(name)
        z_by_input[name] = _rolling_z(column, window)
    weight_sum = sum(weight for name, weight, _s, _k in COMPONENTS if name in usable)
    weights = {
        name: weight / weight_sum
        for name, weight, _s, _k in COMPONENTS
        if name in usable and weight_sum
    }

    net_history = [
        {"date": dates[i], "value": round(value, 1), "high": round(value, 1), "low": round(value, 1)}
        for i, value in enumerate(net)
        if value is not None
    ]
    last_net_i = max(i for i, value in enumerate(net) if value is not None)
    score_history: list[dict[str, Any]] = []
    last_score_i: int | None = None
    if weights:
        for i in range(len(dates)):
            parts = []
            for name, _w, sign, _k in COMPONENTS:
                if name not in weights:
                    continue
                z = z_by_input[name][i]
                if z is None:
                    parts = []
                    break
                parts.append((name, sign, z))
            if not parts:
                continue
            weighted = sum(weights[name] * sign * z for name, sign, z in parts)
            score_history.append({
                "date": dates[i],
                "value": score_from_z(weighted),
                "high": score_from_z(weighted),
                "low": score_from_z(weighted),
            })
            last_score_i = i

    contributions: list[dict[str, Any]] = []
    omitted: list[str] = []
    weighted_z = None
    if last_score_i is not None:
        weighted_z = 0.0
        for name, nominal, sign, key in COMPONENTS:
            if name not in weights:
                omitted.append(key)
                contributions.append({
                    "key": key,
                    "input": name,
                    "weight": nominal,
                    "weight_used": 0.0,
                    "sign": sign,
                    "z": None,
                    "weighted_z": None,
                    "omitted": True,
                })
                continue
            z = z_by_input[name][last_score_i]
            piece = weights[name] * sign * float(z)
            weighted_z += piece
            contributions.append({
                "key": key,
                "input": name,
                "weight": nominal,
                "weight_used": round(weights[name], 4),
                "sign": sign,
                "z": round(float(z), 3),
                "weighted_z": round(piece, 3),
                "input_value": None if aligned[name][last_score_i] is None else round(float(aligned[name][last_score_i]), 3),
                "omitted": False,
            })

    def _obs(i: int, back: int) -> float | None:
        j = i - back
        if j < 0 or net[i] is None or net[j] is None:
            return None
        return round(float(net[i]) - float(net[j]), 1)

    walcl_as_of = series["walcl"][-1][0] if series.get("walcl") else None
    return {
        "net_history": net_history,
        "score_history": score_history,
        "net_value": round(float(net[last_net_i]), 1),
        "net_as_of": dates[last_net_i],
        "change_1w": _obs(last_net_i, OBS_1W),
        "change_4w": _obs(last_net_i, OBS_4W),
        "walcl_as_of": walcl_as_of,
        "score": None if last_score_i is None else score_history[-1]["value"],
        "score_as_of": None if last_score_i is None else dates[last_score_i],
        "weighted_z": None if weighted_z is None else round(weighted_z, 3),
        "band": None if last_score_i is None else band_of(score_history[-1]["value"]),
        "contributions": contributions,
        "omitted": omitted,
    }


def _signed_change_label(value: float | None, suffix: str) -> str:
    if value is None:
        return f"{suffix} --"
    sign = "+" if value > 0 else ""
    return f"{suffix} {sign}{value:.0f}B"


def _net_metric(built: dict[str, Any]) -> dict[str, Any]:
    history = built["net_history"]
    decimals = 1
    last = history[-1]["value"]
    prev = history[-2]["value"] if len(history) > 1 else last
    change = built["change_1w"]
    if change is None:
        change = round(last - prev, decimals)
    base = (last - change) if change is not None else None
    vals = [row["value"] for row in history]
    c1 = _signed_change_label(built["change_1w"], "1週")
    c4 = _signed_change_label(built["change_4w"], "4週")
    e1 = _signed_change_label(built["change_1w"], "1w")
    e4 = _signed_change_label(built["change_4w"], "4w")
    anchor = built.get("walcl_as_of") or ""
    return {
        "key": "net_liq",
        "category": "liquidity",
        "symbol": "WALCL-TGA-RRP",
        "name_zh": "淨流動性",
        "name_en": "NET LIQUIDITY",
        "kanji": "淨",
        "unit": "$B",
        "decimals": decimals,
        "color": "#ffd700",
        "value": last,
        "display_override": money_label(last),
        "prev_value": round(last - change, decimals) if change is not None else prev,
        "change": change,
        "change_pct": round((change / base) * 100.0, 2) if base else 0.0,
        "change_1w": built["change_1w"],
        "change_4w": built["change_4w"],
        "delta_unit": "$B",
        "high_period": round(max(vals), decimals),
        "low_period": round(min(vals), decimals),
        "as_of": built["net_as_of"],
        "source": "WALCL − TGA − ON RRP, $ billions. Weekly WALCL is carried forward.",
        "status": "ok",
        "chart_style": "long",
        "liquidity_sign": 1,
        "sub_label": f"{c1} · {c4} · WALCL {anchor}",
        "sub_label_en": f"{e1} · {e4} · WALCL {anchor}",
        "history": history,
    }


_BAND_ZH = {"loose": "偏寬鬆", "neutral": "中性", "tight": "偏緊"}
_BAND_EN = {"loose": "Easy", "neutral": "Neutral", "tight": "Tight"}
_BAND_COLOR = {"loose": "#00ff9d", "neutral": "#ffb800", "tight": "#ff2244"}


def _score_metric(built: dict[str, Any]) -> dict[str, Any]:
    history = built["score_history"]
    score = float(built["score"])
    prev = history[-2]["value"] if len(history) > 1 else score
    change = round(score - prev, 1)
    band = built["band"]
    vals = [row["value"] for row in history]
    return {
        "key": "liq_score",
        "category": "liquidity",
        "symbol": "LIQ",
        "name_zh": "流動性綜合指數",
        "name_en": "LIQUIDITY COMPOSITE",
        "kanji": "流",
        "unit": "",
        "decimals": 1,
        "color": _BAND_COLOR.get(band, "#ffb800"),
        "value": score,
        "prev_value": prev,
        "change": change,
        "change_pct": change,
        "delta_unit": "pt",
        "high_period": round(max(vals), 1),
        "low_period": round(min(vals), 1),
        "as_of": built["score_as_of"],
        "source": "50 + 20×weighted 252-day z, clipped to 0–100",
        "status": "ok",
        "chart_style": "long",
        "liquidity_sign": 1,
        "score_band": band,
        "weighted_z": built["weighted_z"],
        "contributions": built["contributions"],
        "omitted": built["omitted"],
        "method_zh": METHOD_ZH,
        "method_en": METHOD_EN,
        "sub_label": _BAND_ZH.get(band, ""),
        "sub_label_en": _BAND_EN.get(band, ""),
        "history": history,
    }


def _stale_inputs(metrics: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for k in keys:
        m = metrics.get(k)
        if not isinstance(m, dict):
            continue
        if m.get("stale") or m.get("status") in {"stale", "error"} or m.get("fetch_error"):
            out.append(k)
    return out


def attach_liquidity(metrics: dict[str, Any]) -> list[str]:
    """Fill ``net_liq`` and ``liq_score`` from series already on ``metrics``.

    SOFR−IORB is read from ``sr3`` and is not fetched again. A composite
    shorter than a year is left unpublished. Returns the keys written.
    """
    wanted = ("walcl", "tga", "rrp", "reserves", "srf", "hy_oas", "nfci", "sr3")
    series = {key: _series_of(metrics.get(key)) for key in wanted}
    built = build_composite(series)
    if not built:
        return []
    written: list[str] = []
    net_metric = _net_metric(built)
    stale_net = _stale_inputs(metrics, ("walcl", "tga", "rrp"))
    if stale_net:
        net_metric["stale_components"] = stale_net
        net_metric["stale"] = True
        lag_bits = ", ".join(
            f"{k.upper()} {(metrics.get(k) or {}).get('as_of') or '?'}" for k in stale_net
        )
        net_metric["sub_label"] = f"{net_metric['sub_label']} · 滯後 {lag_bits}"
        net_metric["sub_label_en"] = f"{net_metric['sub_label_en']} · Lag {lag_bits}"
    if _span_days(net_metric["history"]) >= 365:
        metrics["net_liq"] = net_metric
        written.append("net_liq")
    if built["score"] is not None:
        score_metric = _score_metric(built)
        stale_all = _stale_inputs(metrics, wanted)
        if stale_all:
            score_metric["stale_components"] = stale_all
            score_metric["stale"] = True
        if _span_days(score_metric["history"]) >= 365:
            metrics["liq_score"] = score_metric
            written.append("liq_score")
    return written
