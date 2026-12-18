"""Dealer Gamma (GEX) from Cboe delayed SPX/SPY options chains.

Primary: https://cdn-api.cboe.com/api/global/delayed_quotes/options/_SPX.json
Fallback: .../SPY.json

Open interest is an end-of-day print. The fetch refreshes at most once per
US trading day (post-close window) and persists Net GEX + Gamma Flip history
in data/gex_history.json (up to 30 trading days). On Cboe failure the previous
good reading is retained with a clear as_of / data_date label.
"""

from __future__ import annotations

import json
import math
import random
import re
import time
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from refresh_plan import last_published_trading_day, to_et

DATA_DIR = Path(__file__).parent / "data"
HISTORY_FILE = DATA_DIR / "gex_history.json"
SNAPSHOT_FILE = DATA_DIR / "gex_snapshot.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CBOE_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}
SPX_URL = "https://cdn-api.cboe.com/api/global/delayed_quotes/options/_SPX.json"
SPY_URL = "https://cdn-api.cboe.com/api/global/delayed_quotes/options/SPY.json"

OPTION_RE = re.compile(r"^(SPXW?|SPY)(\d{6})([CP])(\d{8})$")
RISK_FREE = 0.045
GRID_STEPS = 81  # ±20% in 0.5% steps
HISTORY_DAYS = 30
NOTE_ZH = (
    "依未平倉量估算，假設做市商多 Call、空 Put；不代表做市商真實持倉。"
    "只反映波動狀態，不是漲跌方向訊號。"
)
NOTE_EN = (
    "Estimated from open interest assuming dealers are long calls and short puts; "
    "not actual dealer positions. Volatility-regime gauge, not a directional signal."
)


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_gamma(spot: float, strike: float, t_years: float, sigma: float, rate: float = RISK_FREE) -> float:
    """Black-Scholes gamma. Returns 0 when inputs are unusable."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return 0.0
    vol_sqrt_t = sigma * math.sqrt(t_years)
    if vol_sqrt_t <= 0:
        return 0.0
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / vol_sqrt_t
    return _norm_pdf(d1) / (spot * vol_sqrt_t)


def parse_option_symbol(symbol: str) -> tuple[str, date, str, float] | None:
    match = OPTION_RE.match(str(symbol or "").strip().upper())
    if not match:
        return None
    root, yymmdd, right, strike_raw = match.groups()
    try:
        expiry = datetime.strptime(yymmdd, "%y%m%d").date()
        strike = int(strike_raw) / 1000.0
    except ValueError:
        return None
    return root, expiry, right, strike


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def quote_date_from_payload(payload: dict[str, Any], *, et_now: datetime | None = None) -> date:
    """OI settlement date for the chain print.

    Cboe open interest updates once after the cash close. The delayed feed's
    wall-clock ``timestamp`` advances intraday without new OI, so ``as_of``
    follows the last published session (18:00 ET gate) rather than that clock.
    """
    del payload  # payload kept for call-site symmetry / future trade-date fields
    ref = et_now if et_now is not None else to_et(datetime.now(timezone.utc))
    return last_published_trading_day(ref, 18, 0)


def spot_from_data(data: dict[str, Any], *, prefer_close: bool) -> float:
    close = _safe_float(data.get("close"))
    current = _safe_float(data.get("current_price"))
    prev = _safe_float(data.get("prev_day_close"))
    if prefer_close and close > 0:
        return close
    if current > 0:
        return current
    if close > 0:
        return close
    if prev > 0:
        return prev
    raise ValueError("Cboe chain missing spot price")


def _dte(expiry: date, quote_day: date) -> int:
    return (expiry - quote_day).days


def _bucket_for_dte(dte: int) -> str:
    if dte <= 0:
        return "0DTE"
    if dte <= 7:
        return "1-7D"
    if dte <= 35:
        return "8-35D"
    return ">35D"


def _impute_iv(contracts: list[dict[str, Any]]) -> None:
    """Fill iv=0 rows from the nearest same-expiry strike that has valid IV."""
    by_exp: dict[date, list[dict[str, Any]]] = {}
    for row in contracts:
        by_exp.setdefault(row["expiry"], []).append(row)
    for rows in by_exp.values():
        valid = [(r["strike"], r["iv"]) for r in rows if r["iv"] > 0]
        if not valid:
            continue
        valid.sort(key=lambda x: x[0])
        for row in rows:
            if row["iv"] > 0:
                continue
            # Nearest strike with IV; prefer same right when ties are close.
            strike = row["strike"]
            best = min(valid, key=lambda pair: (abs(pair[0] - strike), pair[0]))
            row["iv"] = best[1]
            row["iv_imputed"] = True


def normalize_contracts(
    options: list[dict[str, Any]],
    quote_day: date,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in options:
        parsed = parse_option_symbol(raw.get("option") or "")
        if parsed is None:
            continue
        _root, expiry, right, strike = parsed
        if expiry < quote_day:
            continue
        oi = _safe_float(raw.get("open_interest"))
        if oi <= 0:
            continue
        gamma = _safe_float(raw.get("gamma"))
        iv = _safe_float(raw.get("iv"))
        out.append({
            "expiry": expiry,
            "right": right,
            "strike": strike,
            "oi": oi,
            "gamma": gamma,
            "iv": iv,
            "iv_imputed": False,
            "dte": _dte(expiry, quote_day),
        })
    _impute_iv(out)
    return out


def dollar_gex(gamma: float, oi: float, spot: float, right: str) -> float:
    """Dealer GEX in dollars per 1% move. Calls +, puts −."""
    raw = gamma * oi * 100.0 * spot * spot * 0.01
    return raw if right == "C" else -raw


def _net_gex_billions(contracts: list[dict[str, Any]], spot: float) -> float:
    total = 0.0
    for row in contracts:
        g = row["gamma"]
        if g == 0 and row["iv"] > 0 and row["dte"] >= 0:
            t_years = max(row["dte"], 0) / 365.0
            if t_years <= 0:
                t_years = 1.0 / (365.0 * 24.0)  # same-day floor
            g = bs_gamma(spot, row["strike"], t_years, row["iv"])
        total += dollar_gex(g, row["oi"], spot, row["right"])
    return total / 1e9


def _bs_net_gex_at_spot(contracts: list[dict[str, Any]], spot: float) -> float:
    total = 0.0
    for row in contracts:
        if row["iv"] <= 0:
            continue
        t_years = max(row["dte"], 0) / 365.0
        if t_years <= 0:
            t_years = 1.0 / (365.0 * 24.0)
        g = bs_gamma(spot, row["strike"], t_years, row["iv"])
        total += dollar_gex(g, row["oi"], spot, row["right"])
    return total / 1e9


def gamma_flip_level(contracts: list[dict[str, Any]], spot: float) -> float | None:
    """Zero-gamma crossing nearest to spot on a ±20% grid."""
    if spot <= 0 or not contracts:
        return None
    lo = spot * 0.80
    hi = spot * 1.20
    if hi <= lo:
        return None
    step = (hi - lo) / (GRID_STEPS - 1)
    xs: list[float] = []
    ys: list[float] = []
    for i in range(GRID_STEPS):
        s = lo + step * i
        xs.append(s)
        ys.append(_bs_net_gex_at_spot(contracts, s))
    crossings: list[float] = []
    for i in range(len(xs) - 1):
        y0, y1 = ys[i], ys[i + 1]
        if y0 == 0:
            crossings.append(xs[i])
            continue
        if y0 * y1 > 0:
            continue
        if y1 == y0:
            continue
        # Linear interpolate zero.
        frac = abs(y0) / (abs(y0) + abs(y1))
        crossings.append(xs[i] + frac * (xs[i + 1] - xs[i]))
    if not crossings:
        # Degenerate: pick grid point closest to zero GEX.
        best_i = min(range(len(ys)), key=lambda i: abs(ys[i]))
        if abs(ys[best_i]) < 1e-6:
            return round(xs[best_i], 2)
        return None
    nearest = min(crossings, key=lambda x: abs(x - spot))
    return round(nearest, 2)


def gex_curve(contracts: list[dict[str, Any]], spot: float) -> list[dict[str, float]]:
    lo = spot * 0.80
    hi = spot * 1.20
    step = (hi - lo) / (GRID_STEPS - 1)
    out: list[dict[str, float]] = []
    for i in range(GRID_STEPS):
        s = lo + step * i
        out.append({"spot": round(s, 2), "gex": round(_bs_net_gex_at_spot(contracts, s), 4)})
    return out


def walls(contracts: list[dict[str, Any]], spot: float) -> tuple[float | None, float | None]:
    call_by_k: dict[float, float] = {}
    put_by_k: dict[float, float] = {}
    for row in contracts:
        g = row["gamma"]
        if g == 0 and row["iv"] > 0:
            t_years = max(row["dte"], 0) / 365.0
            if t_years <= 0:
                t_years = 1.0 / (365.0 * 24.0)
            g = bs_gamma(spot, row["strike"], t_years, row["iv"])
        contrib = abs(dollar_gex(g, row["oi"], spot, row["right"]))
        if row["right"] == "C" and row["strike"] >= spot:
            call_by_k[row["strike"]] = call_by_k.get(row["strike"], 0.0) + contrib
        elif row["right"] == "P" and row["strike"] <= spot:
            put_by_k[row["strike"]] = put_by_k.get(row["strike"], 0.0) + contrib
    call_wall = max(call_by_k.items(), key=lambda kv: kv[1])[0] if call_by_k else None
    put_wall = max(put_by_k.items(), key=lambda kv: kv[1])[0] if put_by_k else None
    return (
        round(call_wall, 2) if call_wall is not None else None,
        round(put_wall, 2) if put_wall is not None else None,
    )


def bucket_breakdown(contracts: list[dict[str, Any]], spot: float) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {
        "0DTE": [],
        "1-7D": [],
        "8-35D": [],
        ">35D": [],
    }
    for row in contracts:
        groups[_bucket_for_dte(row["dte"])].append(row)
    order = ("0DTE", "1-7D", "8-35D", ">35D")
    out: list[dict[str, Any]] = []
    for key in order:
        rows = groups[key]
        net = round(_net_gex_billions(rows, spot), 4) if rows else 0.0
        flip = gamma_flip_level(rows, spot) if rows else None
        out.append({
            "key": key,
            "label_zh": key,
            "label_en": key,
            "net_gex": net,
            "flip": flip,
            "contracts": len(rows),
        })
    return out


def regime_labels(net_gex: float) -> tuple[str, str]:
    if net_gex >= 0:
        return "正 Gamma · 抑波", "Positive Gamma · Dampening"
    return "負 Gamma · 放大", "Negative Gamma · Amplifying"


def compute_gex_metrics(
    payload: dict[str, Any],
    *,
    source_symbol: str,
    prefer_close: bool,
) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        raise ValueError("Invalid Cboe options payload")
    options = data.get("options") or []
    if not isinstance(options, list) or not options:
        raise ValueError("Cboe options chain empty")
    quote_day = quote_date_from_payload(payload)
    spot = spot_from_data(data, prefer_close=prefer_close)
    contracts = normalize_contracts(options, quote_day)
    if not contracts:
        raise ValueError("No live contracts with open interest")

    net_all = round(_net_gex_billions(contracts, spot), 4)
    flip = gamma_flip_level(contracts, spot)
    dist = None
    if flip and flip > 0:
        dist = round((spot - flip) / flip * 100.0, 2)
    call_wall, put_wall = walls(contracts, spot)
    near = [c for c in contracts if c["dte"] <= 35]
    net_35 = round(_net_gex_billions(near, spot), 4)
    flip_35 = gamma_flip_level(near, spot)
    buckets = bucket_breakdown(contracts, spot)
    curve = gex_curve(contracts, spot)
    regime_zh, regime_en = regime_labels(net_all)

    return {
        "quote_day": quote_day.isoformat(),
        "spot": round(spot, 2),
        "source_symbol": source_symbol,
        "net_gex": net_all,
        "flip": flip,
        "distance_to_flip_pct": dist,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "net_gex_35d": net_35,
        "flip_35d": flip_35,
        "buckets": buckets,
        "curve": curve,
        "regime_zh": regime_zh,
        "regime_en": regime_en,
        "contract_count": len(contracts),
        "iv_imputed_count": sum(1 for c in contracts if c.get("iv_imputed")),
    }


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


def load_history() -> list[dict[str, Any]]:
    raw = _load_json(HISTORY_FILE)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        day = str(row.get("date") or "")[:10]
        if not day:
            continue
        try:
            net = float(row["net_gex"])
        except (KeyError, TypeError, ValueError):
            continue
        flip = row.get("flip")
        try:
            flip_f = float(flip) if flip is not None else None
        except (TypeError, ValueError):
            flip_f = None
        out.append({"date": day, "net_gex": round(net, 4), "flip": flip_f})
    out.sort(key=lambda r: r["date"])
    return out[-HISTORY_DAYS:]


def append_history(quote_day: str, net_gex: float, flip: float | None) -> list[dict[str, Any]]:
    rows = [r for r in load_history() if r["date"] != quote_day]
    rows.append({"date": quote_day, "net_gex": round(net_gex, 4), "flip": flip})
    rows.sort(key=lambda r: r["date"])
    rows = rows[-HISTORY_DAYS:]
    _save_json(HISTORY_FILE, rows)
    return rows


def _http_get_cboe(url: str, timeout: int = 45) -> bytes:
    attempts = 3
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=CBOE_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts - 1:
                break
            delay = 0.7 * (2 ** attempt) + random.uniform(0, 0.3)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def fetch_cboe_chain(url: str, timeout: int = 45) -> dict[str, Any]:
    raw = json.loads(_http_get_cboe(url, timeout=timeout).decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Cboe response is not an object")
    return raw


def _already_fresh(metric: dict[str, Any] | None, now: datetime) -> bool:
    if not isinstance(metric, dict) or metric.get("status") == "error":
        return False
    as_of = str(metric.get("as_of") or "")[:10]
    if not as_of:
        return False
    # OI settles after the cash close; treat 18:00 ET like other daily Cboe prints.
    # Require an exact match so an intraday-stamped as_of cannot skip the
    # post-close refresh once the published session advances.
    target = last_published_trading_day(now, 18, 0).isoformat()
    return as_of == target


def _metric_from_calc(
    calc: dict[str, Any],
    *,
    history: list[dict[str, Any]],
    source: str,
    underlier: str,
) -> dict[str, Any]:
    net = float(calc["net_gex"])
    prev = history[-2]["net_gex"] if len(history) >= 2 else net
    change = round(net - prev, 4)
    change_pct = round((change / abs(prev) * 100.0), 2) if prev else 0.0
    dist = calc.get("distance_to_flip_pct")
    dist_txt = "—"
    if isinstance(dist, (int, float)):
        dist_txt = f"{dist:+.1f}%"
    display = f"{net:+.2f}"
    hist_vals = [float(h["net_gex"]) for h in history] or [net]
    return {
        "key": "dealer_gex",
        "category": "sentiment",
        "symbol": underlier,
        "name_zh": "做市商 Gamma",
        "name_en": "DEALER GAMMA",
        "kanji": "Γ",
        "unit": "$B/1%",
        "decimals": 2,
        "color": "#00ff9d" if net >= 0 else "#ff2a85",
        "value": net,
        "display_override": display,
        "prev_value": round(prev, 4),
        "change": change,
        "change_pct": change_pct,
        "delta_unit": "$B",
        "high_period": round(max(hist_vals), 4),
        "low_period": round(min(hist_vals), 4),
        "as_of": calc["quote_day"],
        "data_date": calc["quote_day"],
        "source": source,
        "status": "ok",
        "chart_style": "long",
        "sub_label": calc["regime_zh"],
        "sub_label_en": calc["regime_en"],
        "regime": "positive" if net >= 0 else "negative",
        "regime_zh": calc["regime_zh"],
        "regime_en": calc["regime_en"],
        "spot": calc["spot"],
        "flip": calc["flip"],
        "distance_to_flip_pct": dist,
        "distance_label_zh": f"距 Flip {dist_txt}",
        "distance_label_en": f"vs Flip {dist_txt}",
        "call_wall": calc["call_wall"],
        "put_wall": calc["put_wall"],
        "net_gex_35d": calc["net_gex_35d"],
        "flip_35d": calc["flip_35d"],
        "buckets": calc["buckets"],
        "curve": calc["curve"],
        "contract_count": calc["contract_count"],
        "iv_imputed_count": calc["iv_imputed_count"],
        "note_zh": NOTE_ZH,
        "note_en": NOTE_EN,
        "history": [
            {
                "date": h["date"],
                "value": h["net_gex"],
                "net_gex": h["net_gex"],
                "flip": h.get("flip"),
                "high": h["net_gex"],
                "low": h["net_gex"],
            }
            for h in history
        ],
    }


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
    raise ValueError(reason)


def fetch_dealer_gex(prev_cached: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch / compute dealer GEX. Never raises after a prior good reading exists."""
    now = datetime.now(timezone.utc)
    if _already_fresh(prev_cached, now):
        return dict(prev_cached)  # type: ignore[arg-type]

    snap = _load_json(SNAPSHOT_FILE)
    if isinstance(snap, dict) and _already_fresh(snap, now):
        return dict(snap)

    errors: list[str] = []
    calc: dict[str, Any] | None = None
    source = "Cboe Delayed Options"
    underlier = "SPX"

    try:
        payload = fetch_cboe_chain(SPX_URL)
        calc = compute_gex_metrics(payload, source_symbol="SPX", prefer_close=False)
        source = "Cboe Delayed Options (SPX)"
        underlier = "SPX"
    except Exception as exc:
        errors.append(f"SPX: {exc}")
        try:
            payload = fetch_cboe_chain(SPY_URL)
            calc = compute_gex_metrics(payload, source_symbol="SPY", prefer_close=True)
            source = "Cboe Delayed Options (SPY fallback)"
            underlier = "SPY"
        except Exception as exc2:
            errors.append(f"SPY: {exc2}")

    if calc is None:
        msg = "; ".join(errors) or "Cboe GEX fetch failed"
        # When a prior metric is in the merge base, raise so fetch_metrics keeps
        # it and records fetch_error. Cold start may still recover from snapshot.
        if isinstance(prev_cached, dict) and prev_cached.get("value") is not None:
            raise ValueError(msg)
        return _retain_previous(None, msg)

    history = append_history(calc["quote_day"], float(calc["net_gex"]), calc.get("flip"))
    metric = _metric_from_calc(calc, history=history, source=source, underlier=underlier)
    _save_json(SNAPSHOT_FILE, metric)
    return metric
