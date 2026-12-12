"""JMIC maritime threat level fetcher, PDF parser, and 1-year history store.

Source: UKMTO JMIC Products page (https://www.ukmto.org/partner-products/jmic-products)
and its backing Sitecore products API on sccd.royalnavy.mod.uk.

JMIC publishes numbered Advisory Updates (starting Update 1 on 2026-03-01, latest
Update 121 on 2026-12-10) plus ad-hoc Advisory Notes (e.g. Blockade Updates).
Each Advisory Update PDF from Update 34 onward includes a "Regional Threat Overview"
table rating maritime areas on a 5-level scale:
  1. Low          (<10%,  attack highly unlikely)
  2. Moderate     (<25%,  possible but unlikely)
  3. Substantial  (~50%,  likely / strong possibility)
  4. Severe       (~75%,  highly likely)
  5. Critical     (>90%,  almost certain)

Area naming mapping (JMIC PDF -> canonical dashboard area):
  - Strait of Hormuz                  -> strait_of_hormuz (荷莫茲, pinned)
  - Gulf of Oman                      -> gulf_of_oman     (阿曼灣, pinned)
  - Arabian Gulf                      -> persian_gulf     (波斯灣)
  - Arabian Sea                       -> arabian_sea      (阿拉伯海)
  - Gulf of Aden                      -> gulf_of_aden     (亞丁灣)
  - Bab el-Mandeb / Southern Red Sea  -> bab_el_mandeb    (曼德海峽與紅海南段)
  - Somali Coast / Somali Basin       -> somalia          (索馬利亞)
  - Northern Red Sea / Suez Canal     -> northern_red_sea (紅海北段與蘇伊士)
  - Eastern Mediterranean             -> eastern_med      (東地中海)

Updates 34-50 used combined rows (e.g. "Arabian Gulf / Strait of Hormuz",
"Gulf of Oman / Arabian Sea", "Bab el-Mandeb / Gulf of Aden / Southern Red Sea"),
which map to each constituent area. Updates 1-33 preceded the structured table
and are extracted from explicit per-area prose statements where present.
"""

from __future__ import annotations

import email.utils
import html as html_lib
import http.client
import io
import json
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

from pypdf import PdfReader

JMIC_PAGE_URL = "https://www.ukmto.org/partner-products/jmic-products"
JMIC_API_HOSTS = ("https://sccd.royalnavy.mod.uk", "https://sc.royalnavy.mod.uk")
DEFAULT_PRODUCT_FOLDER_ID = "bee84ca9-a170-4939-a19d-616129daf9bd"
HISTORY_FILE = Path(__file__).parent / "data" / "jmic_history.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_MAX_RETRY_AFTER = 15.0

LEVEL_ORDER: tuple[str, ...] = ("Low", "Moderate", "Substantial", "Severe", "Critical")
LEVEL_META: dict[str, dict[str, Any]] = {
    "Low": {
        "num": 1,
        "prob": "<10%",
        "desc_zh": "極不可能",
        "desc_en": "Highly unlikely",
        "color": "#00ff9d",
    },
    "Moderate": {
        "num": 2,
        "prob": "<25%",
        "desc_zh": "可能但機率低",
        "desc_en": "Possible but unlikely",
        "color": "#38bdf8",
    },
    "Substantial": {
        "num": 3,
        "prob": "~50%",
        "desc_zh": "很有可能",
        "desc_en": "Likely",
        "color": "#ffb800",
    },
    "Severe": {
        "num": 4,
        "prob": "~75%",
        "desc_zh": "極有可能",
        "desc_en": "Highly likely",
        "color": "#ff6b35",
    },
    "Critical": {
        "num": 5,
        "prob": ">90%",
        "desc_zh": "幾乎確定",
        "desc_en": "Almost certain",
        "color": "#ff2244",
    },
}
LEVEL_NUM_TO_NAME: dict[int, str] = {meta["num"]: name for name, meta in LEVEL_META.items()}

# Pinned areas (Hormuz & Gulf of Oman) come first.
AREAS: tuple[dict[str, Any], ...] = (
    {
        "key": "strait_of_hormuz",
        "name_zh": "荷莫茲海峽",
        "short_zh": "荷莫茲",
        "name_en": "Strait of Hormuz",
        "jmic_name": "Strait of Hormuz",
        "pinned": True,
        "color": "#ff2a85",
    },
    {
        "key": "gulf_of_oman",
        "name_zh": "阿曼灣",
        "short_zh": "阿曼灣",
        "name_en": "Gulf of Oman",
        "jmic_name": "Gulf of Oman",
        "pinned": True,
        "color": "#ffb800",
    },
    {
        "key": "persian_gulf",
        "name_zh": "波斯灣",
        "short_zh": "波斯灣",
        "name_en": "Persian Gulf",
        "jmic_name": "Arabian Gulf",
        "pinned": False,
        "color": "#ff6b35",
    },
    {
        "key": "arabian_sea",
        "name_zh": "阿拉伯海",
        "short_zh": "阿拉伯海",
        "name_en": "Arabian Sea",
        "jmic_name": "Arabian Sea",
        "pinned": False,
        "color": "#38bdf8",
    },
    {
        "key": "gulf_of_aden",
        "name_zh": "亞丁灣",
        "short_zh": "亞丁灣",
        "name_en": "Gulf of Aden",
        "jmic_name": "Gulf of Aden",
        "pinned": False,
        "color": "#b366ff",
    },
    {
        "key": "bab_el_mandeb",
        "name_zh": "曼德海峽與紅海南段",
        "short_zh": "曼德/南紅海",
        "name_en": "Bab el-Mandeb & Southern Red Sea",
        "jmic_name": "Bab el-Mandeb / Southern Red Sea",
        "pinned": False,
        "color": "#00f5ff",
    },
    {
        "key": "somalia",
        "name_zh": "索馬利亞",
        "short_zh": "索馬利亞",
        "name_en": "Somalia",
        "jmic_name": "Somali Coast / Somali Basin",
        "pinned": False,
        "color": "#a3e635",
    },
    {
        "key": "northern_red_sea",
        "name_zh": "紅海北段與蘇伊士",
        "short_zh": "北紅海/蘇伊士",
        "name_en": "Northern Red Sea & Suez",
        "jmic_name": "Northern Red Sea / Suez Canal",
        "pinned": False,
        "color": "#2dd4bf",
    },
    {
        "key": "eastern_med",
        "name_zh": "東地中海",
        "short_zh": "東地中海",
        "name_en": "Eastern Mediterranean",
        "jmic_name": "Eastern Mediterranean",
        "pinned": False,
        "color": "#818cf8",
    },
)
AREA_BY_KEY: dict[str, dict[str, Any]] = {a["key"]: a for a in AREAS}
AREA_MAPPING: dict[str, str] = {a["jmic_name"]: a["key"] for a in AREAS}
PINNED_KEYS: tuple[str, ...] = tuple(a["key"] for a in AREAS if a["pinned"])

_AREA_MATCHERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("persian_gulf", re.compile(r"\b(?:arabian|persian)\s+gulf\b", re.I)),
    ("strait_of_hormuz", re.compile(r"\bstrait\s+of\s+hormuz\b", re.I)),
    ("gulf_of_oman", re.compile(r"\bgulf\s+of\s+oman\b", re.I)),
    ("arabian_sea", re.compile(r"\barabian\s+sea\b", re.I)),
    ("gulf_of_aden", re.compile(r"\bgulf\s+of\s+aden\b", re.I)),
    ("bab_el_mandeb", re.compile(r"\bbab\s+el[\s\-]mandeb\b|\bsouthern\s+red\s+sea\b", re.I)),
    ("somalia", re.compile(r"\bsomali(?:a|\s+coast|\s+basin)\b", re.I)),
    ("northern_red_sea", re.compile(r"\bnorthern\s+red\s+sea\b|\bsuez(?:\s+canal)?\b", re.I)),
    ("eastern_med", re.compile(r"\beastern\s+mediterranean\b", re.I)),
)

_LEVEL_WORDS = r"LOW|MODERATE|SUBSTANTIAL|SEVERE|CRITICAL"

_TABLE_BLOCK_RE = re.compile(
    r"Region\s+Threat\s+Level\s+Notes\s*\n(.*?)"
    r"(?:\n\s*JMIC\s+Regional\s+Threat\s+Levels"
    r"|\n\s*\d+\.\s+[A-Z]"
    r"|\n\s*Joint\s+Maritime\s+Information\s+Center"
    r"|\Z)",
    re.S | re.I,
)

_TABLE_ROW_RE = re.compile(
    r"(?:^|\n)\s*("
    r"(?:(?:Arabian|Persian)\s+Gulf(?:\s*/\s*(?:Strait\s+of\s*\n?\s*Hormuz))?)"
    r"|(?:Strait\s+of\s*\n?\s*Hormuz)"
    r"|(?:Gulf\s+of\s+Oman(?:\s*/\s*(?:Arabian\s*\n?\s*Sea))?)"
    r"|(?:Arabian\s+Sea)"
    r"|(?:Gulf\s+of\s+Aden)"
    r"|(?:(?:Southern\s+Red\s+Sea|Bab\s+el-Mandeb)"
    r"(?:\s*/\s*\n?\s*(?:Bab\s+el-Mandeb|Gulf\s+of\s+Aden|Southern\s+Red\s+Sea)){0,2})"
    r"|(?:Somali\s+Coast\s*/\s*\n?\s*Somali\s+Basin|Somalia)"
    r"|(?:Northern\s+Red\s+Sea\s*/\s*\n?\s*Suez(?:\s*\n?\s*Canal)?)"
    r"|(?:Eastern\s*\n?\s*Mediterranean)"
    r")\s+(" + _LEVEL_WORDS + r")\b",
    re.I,
)

_OUTLOOK_HEADING_RE = re.compile(
    r"(?:^|\n)\s*5[A-I]\.\s*([^\n]+?)\s*(?:\([^)]*\))?\s*\n(.*?)(?=(?:\n\s*5[A-I]\.|\n\s*ANNEXES|\Z))",
    re.S | re.I,
)

_UPDATE_NUM_RE = re.compile(r"update[\s_-]*0*(\d+)", re.I)
_LEADING_NUM_RE = re.compile(r"^\s*0*(\d+)\s+JMIC\s+Advisory", re.I)
_DATE_RANGE_RE = re.compile(
    r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\s*$",
)
_FULL_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(20\d{2})\b",
    re.I,
)


def _normalize_text(text: str) -> str:
    return re.sub(r"[\u2010-\u2015\u2212]", "-", text or "").replace("\u00a0", " ")


def normalize_level(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = str(raw).strip().capitalize()
    return cleaned if cleaned in LEVEL_META else None


def _clean_reason(raw: str, max_len: int = 165) -> str:
    text = re.sub(r"\s+", " ", _normalize_text(raw)).strip()
    # Remove stray trailing page numbers or section headers
    text = re.sub(r"\s+\d{1,2}\s*$", "", text).strip()
    if not text:
        return ""
    # Prefer the first complete sentence (or two short sentences) within max_len.
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    if sentences:
        picked = sentences[0]
        if len(picked) < 75 and len(sentences) > 1 and len(picked) + 1 + len(sentences[1]) <= max_len:
            picked = f"{picked} {sentences[1]}"
        text = picked
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return f"{cut}…"


def _parse_retry_after(header_value: str | None) -> float | None:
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
        return max(0.0, min((target - datetime.now(timezone.utc)).total_seconds(), _MAX_RETRY_AFTER))
    except Exception:
        return None


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    retries: int = 3,
    backoff_base: float = 0.6,
    deadline: float | None = None,
) -> bytes:
    headers = {"User-Agent": UA}
    if extra_headers:
        headers.update(extra_headers)
    attempts = max(1, retries + 1)
    last_exc: Exception | None = None
    for attempt in range(attempts):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                raise TimeoutError(f"JMIC request deadline exceeded for {url}")
            req_timeout = min(timeout, max(1.0, remaining))
        else:
            req_timeout = timeout
        delay: float | None = None
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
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
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= delay + 0.5:
                raise last_exc if last_exc is not None else TimeoutError(f"JMIC deadline exceeded for {url}")
        time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"No response for {url}")


def _extract_publish_date(full_text: str, fallback_date: str | None = None) -> str | None:
    txt = _normalize_text(full_text)
    # Cover page commonly has: "Update 121 to JMIC Advisory Note: 01 March - 10 December 2026"
    m_hdr = re.search(
        r"Update\s+\d+\s+to\s+JMIC\s+Advisory\s+Note\s*:?\s*[^\n]*?-\s*"
        r"(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2})",
        txt,
        re.I,
    )
    if m_hdr:
        dt = _parse_english_date(m_hdr.group(1))
        if dt:
            return dt
    # Fallback to explicit fallback_date from UKMTO API metadata (YYYY-MM-DD)
    if fallback_date and re.match(r"^\d{4}-\d{2}-\d{2}", fallback_date):
        return fallback_date[:10]
    # Last resort: latest full date on cover page
    dates = []
    for day_s, mon_s, yr_s in _FULL_DATE_RE.findall(txt[:3000]):
        dt = _parse_english_date(f"{day_s} {mon_s} {yr_s}")
        if dt:
            dates.append(dt)
    return max(dates) if dates else None


def _parse_english_date(raw: str) -> str | None:
    cleaned = re.sub(r"\s+", " ", raw.strip())
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _extract_update_number(full_text: str, fallback_update: int | None = None) -> int | None:
    txt = _normalize_text(full_text)
    m = re.search(r"Update\s+0*(\d+)\s+to\s+JMIC\s+Advisory", txt, re.I)
    if m:
        return int(m.group(1))
    if fallback_update is not None:
        return int(fallback_update)
    m2 = _UPDATE_NUM_RE.search(txt[:3000])
    if m2:
        return int(m2.group(1))
    return None


def _extract_overall_level(full_text: str) -> str | None:
    txt = _normalize_text(full_text)
    m = re.search(
        r"(?:Regional|Overall(?:\s+Maritime)?)\s+(?:Threat|Risk)\s+Level\s*[:\s]+\W*(" + _LEVEL_WORDS + r")\b",
        txt,
        re.I,
    )
    return normalize_level(m.group(1)) if m else None


def _parse_table_areas(txt: str) -> dict[str, dict[str, Any]]:
    m = _TABLE_BLOCK_RE.search(txt)
    if not m:
        return {}
    block = m.group(1)
    matches = list(_TABLE_ROW_RE.finditer(block))
    areas: dict[str, dict[str, Any]] = {}
    for i, mm in enumerate(matches):
        raw_label = re.sub(r"\s+", " ", mm.group(1)).strip()
        lvl = normalize_level(mm.group(2))
        if not lvl:
            continue
        note_start = mm.end()
        note_end = matches[i + 1].start() if i + 1 < len(matches) else len(block)
        reason = _clean_reason(block[note_start:note_end])
        for key, pat in _AREA_MATCHERS:
            if pat.search(raw_label):
                areas[key] = {
                    "level": lvl,
                    "reason": reason,
                    "jmic_name": raw_label,
                }
    return areas


def _parse_outlook_areas(txt: str) -> dict[str, dict[str, Any]]:
    """Fallback parser using Section 5. Outlook subsections (5A..5I)."""
    areas: dict[str, dict[str, Any]] = {}
    for mm in _OUTLOOK_HEADING_RE.finditer(txt):
        heading = re.sub(r"\s+", " ", mm.group(1)).strip()
        body = mm.group(2)
        ml = re.search(
            r"threat\s+level\s+(?:remains|is|has\s+been\s+\w+\s+to|assessed\s+at)\s+(?:a\s+)?(" + _LEVEL_WORDS + r")\b",
            body[:500],
            re.I,
        )
        if not ml:
            continue
        lvl = normalize_level(ml.group(1))
        if not lvl:
            continue
        reason = _clean_reason(body[:500])
        for key, pat in _AREA_MATCHERS:
            if pat.search(heading):
                areas[key] = {
                    "level": lvl,
                    "reason": reason,
                    "jmic_name": heading,
                }
    return areas


def _parse_prose_areas(txt: str) -> dict[str, dict[str, Any]]:
    """Fallback parser for early Advisory Updates (#1-#33) before the table existed."""
    one_line = re.sub(r"\s+", " ", txt)
    areas: dict[str, dict[str, Any]] = {}
    level_stmt_re = re.compile(
        r"\b(" + _LEVEL_WORDS + r")\s+(?:threat|risk)\s+level\b"
        r"|\b(?:threat|risk)\s+(?:level|environment)\b[^.]{0,90}?\b(?:is|remains?|at|assessed\s+at)\s+(?:a\s+|an\s+)?(" + _LEVEL_WORDS + r")\b",
        re.I,
    )
    for sent in re.split(r"(?<=[.!?])\s+", one_line):
        if len(sent) > 450:
            continue
        ml = level_stmt_re.search(sent)
        if not ml:
            continue
        lvl = normalize_level(ml.group(1) or ml.group(2))
        if not lvl:
            continue
        reason = _clean_reason(sent)
        for key, pat in _AREA_MATCHERS:
            if pat.search(sent) and key not in areas:
                areas[key] = {
                    "level": lvl,
                    "reason": reason,
                    "jmic_name": AREA_BY_KEY[key]["jmic_name"],
                }
    return areas


def parse_jmic_pdf_text(
    full_text: str,
    *,
    fallback_date: str | None = None,
    fallback_update: int | None = None,
) -> dict[str, Any]:
    """Parse threat levels, reasons, update number, and date from extracted PDF text."""
    txt = _normalize_text(full_text)
    update_num = _extract_update_number(txt, fallback_update=fallback_update)
    pub_date = _extract_publish_date(txt, fallback_date=fallback_date)
    overall = _extract_overall_level(txt)

    areas = _parse_table_areas(txt)
    parse_mode = "table"
    if len(areas) < 5:
        outlook = _parse_outlook_areas(txt)
        if len(outlook) > len(areas):
            areas = outlook
            parse_mode = "outlook"
    if not areas:
        areas = _parse_prose_areas(txt)
        parse_mode = "prose" if areas else "overall_only"

    if not overall and areas:
        highest = max(LEVEL_META[v["level"]]["num"] for v in areas.values())
        overall = LEVEL_NUM_TO_NAME[highest]

    return {
        "update_number": update_num,
        "date": pub_date,
        "overall_level": overall,
        "parse_mode": parse_mode,
        "areas": areas,
    }


def parse_jmic_pdf_bytes(
    pdf_bytes: bytes,
    *,
    fallback_date: str | None = None,
    fallback_update: int | None = None,
) -> dict[str, Any]:
    """Extract text from PDF bytes via pypdf and parse JMIC threat levels."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages_text = [(page.extract_text() or "") for page in reader.pages]
    full_text = "\n".join(pages_text)
    parsed = parse_jmic_pdf_text(
        full_text,
        fallback_date=fallback_date,
        fallback_update=fallback_update,
    )
    parsed["page_count"] = len(reader.pages)
    return parsed


def extract_product_folder_id(html: str) -> str | None:
    """Extract Sitecore JMIC productFolder UUID from UKMTO __NEXT_DATA__."""
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S | re.I)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except Exception:
        return None
    placeholders = (
        (((data.get("props") or {}).get("pageProps") or {}).get("layoutData") or {})
        .get("sitecore", {})
        .get("route", {})
        .get("placeholders", {})
    )
    for comps in placeholders.values():
        if not isinstance(comps, list):
            continue
        for comp in comps:
            fields = comp.get("fields") if isinstance(comp, dict) else None
            if not isinstance(fields, dict):
                continue
            for field_name in ("productFolder", "productType"):
                node = fields.get(field_name)
                if isinstance(node, dict) and node.get("id"):
                    return str(node["id"])
    return None


def extract_pdf_links_from_html(html: str, base_url: str = JMIC_PAGE_URL) -> list[dict[str, Any]]:
    """Fallback HTML scanner for any *.pdf link mentioning Advisory or Update."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for href, inner in re.findall(r'<a\b[^>]*href=["\']([^"\']+\.pdf[^"\']*)["\'][^>]*>(.*?)</a>', html, re.S | re.I):
        text = re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", inner))).strip()
        blob = f"{href} {text}"
        if not re.search(r"advisory|update", blob, re.I):
            continue
        full_url = urllib.parse.urljoin(base_url, html_lib.unescape(href))
        if full_url in seen:
            continue
        seen.add(full_url)
        found.append({"reference": text or Path(urllib.parse.urlparse(full_url).path).name, "pdfUrl": full_url})
    # Also scan bare *.pdf URLs embedded in scripts/JSON
    for raw_url in re.findall(r'https?://[^\s"\'<>]+\.pdf(?:\?[^\s"\'<>]*)?', html, re.I):
        if not re.search(r"advisory|update", raw_url, re.I):
            continue
        clean_url = html_lib.unescape(raw_url)
        if clean_url in seen:
            continue
        seen.add(clean_url)
        found.append({"reference": Path(urllib.parse.urlparse(clean_url).path).name, "pdfUrl": clean_url})
    return found


def _classify_update_number(item: dict[str, Any]) -> int | None:
    ref = str(item.get("reference") or "")
    name = str(item.get("name") or item.get("productName") or "")
    url = str(item.get("pdfUrl") or "")
    blob = f"{ref} {name} {url}"
    m = _UPDATE_NUM_RE.search(blob)
    if m:
        return int(m.group(1))
    m2 = _LEADING_NUM_RE.match(ref)
    if m2 and "seasonal" not in ref.lower():
        return int(m2.group(1))
    return None


def _is_advisory_item(item: dict[str, Any]) -> bool:
    ptype = str(item.get("productType") or "").lower()
    if ptype and "advis" not in ptype:
        return False
    blob = f"{item.get('reference', '')} {item.get('name', '')} {item.get('productName', '')} {item.get('pdfUrl', '')}"
    return bool(re.search(r"advisory|update", blob, re.I))


def discover_jmic_products(
    *,
    days_back: int = 370,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str | None]:
    """Discover numbered Advisory Updates and latest ad-hoc Advisory Note from UKMTO.

    Returns ``(numbered_updates, latest_ad_hoc, fallback_tag)`` where
    ``numbered_updates`` is sorted ascending by ``update_number``.
    """
    folder_id = DEFAULT_PRODUCT_FOLDER_ID
    page_html: str | None = None
    try:
        page_html = _http_request(JMIC_PAGE_URL, timeout=15.0, retries=2, deadline=deadline).decode("utf-8", "ignore")
        discovered_id = extract_product_folder_id(page_html)
        if discovered_id:
            folder_id = discovered_id
    except Exception:
        page_html = None

    now = datetime.now(timezone.utc)
    date_from = (now - timedelta(days=days_back)).strftime("%Y-%m-%dT00:00:00.000Z")
    date_to = (now + timedelta(days=2)).strftime("%Y-%m-%dT23:59:59.000Z")
    req_body = json.dumps({
        "productFolder": folder_id,
        "DateFrom": date_from,
        "Dateto": date_to,
    }).encode("utf-8")

    raw_items: list[dict[str, Any]] | None = None
    fallback_tag: str | None = None
    api_errors: list[str] = []

    for idx, host in enumerate(JMIC_API_HOSTS):
        url = f"{host}/api/ukmto/products/filtered"
        try:
            resp = _http_request(
                url,
                method="POST",
                body=req_body,
                extra_headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=20.0,
                retries=2,
                deadline=deadline,
            )
            parsed = json.loads(resp.decode("utf-8"))
            if isinstance(parsed, list) and parsed:
                raw_items = parsed
                if idx > 0:
                    fallback_tag = "ukmto_sc_host"
                break
        except Exception as exc:
            api_errors.append(f"{host}/filtered: {exc}")

    # Fallback 1: /latest endpoint
    if raw_items is None:
        for host in JMIC_API_HOSTS:
            url = f"{host}/api/ukmto/products/{folder_id}/latest"
            try:
                resp = _http_request(
                    url,
                    extra_headers={"Accept": "application/json"},
                    timeout=15.0,
                    retries=2,
                    deadline=deadline,
                )
                latest_obj = json.loads(resp.decode("utf-8"))
                if isinstance(latest_obj, dict) and latest_obj.get("pdfUrl"):
                    raw_items = [latest_obj]
                    fallback_tag = "ukmto_latest_api"
                    break
            except Exception as exc:
                api_errors.append(f"{host}/latest: {exc}")

    # Fallback 2: HTML *.pdf link scan if page structure changed
    if raw_items is None and page_html:
        html_links = extract_pdf_links_from_html(page_html)
        if html_links:
            raw_items = html_links
            fallback_tag = "ukmto_html_pdf_scan"

    if not raw_items:
        detail = "; ".join(api_errors) if api_errors else "no JMIC PDF links found"
        raise RuntimeError(f"UKMTO JMIC discovery failed ({detail})")

    by_num: dict[int, dict[str, Any]] = {}
    ad_hocs: list[dict[str, Any]] = []

    for item in raw_items:
        if not isinstance(item, dict) or not item.get("pdfUrl"):
            continue
        if not _is_advisory_item(item):
            continue
        num = _classify_update_number(item)
        issue_date = str(item.get("issueDate") or "")[:10]
        ref = str(item.get("reference") or item.get("productName") or item.get("name") or "").strip()
        pdf_url = str(item["pdfUrl"]).strip()
        if num is None:
            ad_hocs.append({"date": issue_date, "reference": ref, "pdf_url": pdf_url})
            continue
        entry = {
            "update_number": num,
            "issue_date": issue_date,
            "reference": ref,
            "pdf_url": pdf_url,
        }
        cur = by_num.get(num)
        if cur is None:
            by_num[num] = entry
        else:
            # Prefer explicit "Update" naming, and among duplicates (e.g. #13) prefer later issue_date
            cur_has = "update" in cur["reference"].lower()
            new_has = "update" in ref.lower()
            if (new_has and not cur_has) or (new_has == cur_has and issue_date > cur["issue_date"]):
                by_num[num] = entry

    numbered = [by_num[n] for n in sorted(by_num)]
    ad_hocs.sort(key=lambda x: x.get("date") or "", reverse=True)
    latest_ad_hoc = ad_hocs[0] if ad_hocs else None
    return numbered, latest_ad_hoc, fallback_tag


def load_jmic_history(path: Path = HISTORY_FILE) -> dict[str, Any]:
    if path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("updates"), list):
                return doc
        except Exception:
            pass
    return {
        "schema_version": 1,
        "source_page": JMIC_PAGE_URL,
        "area_mapping": dict(AREA_MAPPING),
        "gaps": [],
        "updates": [],
        "latest_ad_hoc": None,
    }


def save_jmic_history(doc: dict[str, Any], path: Path = HISTORY_FILE) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def _compute_gaps(updates: list[dict[str, Any]]) -> list[str]:
    gaps: list[str] = [
        "2026-03-01 前（2025-12 至 2026-02）JMIC 僅發布週報儀表板（紅海胡塞威脅摘要），無九大海域分項威脅矩陣。",
    ]
    if not updates:
        return gaps
    nums = sorted({int(u["update_number"]) for u in updates if u.get("update_number") is not None})
    if nums:
        missing = [n for n in range(nums[0], nums[-1] + 1) if n not in set(nums)]
        if missing:
            label = ", ".join(f"#{n}" for n in missing[:10])
            gaps.append(f"UKMTO 檔案庫未收錄之編號：{label}。")
    early_partial = [u["update_number"] for u in updates if len(u.get("areas") or {}) < 9]
    if early_partial:
        gaps.append(
            f"早期更新（Update #{min(early_partial)}–#{max(early_partial)}）尚未拆出完整九大海域表，僅收錄 PDF 明列之區域。"
        )
    return gaps


def _compute_gaps_en(updates: list[dict[str, Any]]) -> list[str]:
    gaps: list[str] = [
        "Before 2026-03-01 (Dec 2025–Feb 2026), JMIC published Weekly Dashboards (Red Sea Houthi summaries) without the 9-area threat matrix.",
    ]
    if not updates:
        return gaps
    nums = sorted({int(u["update_number"]) for u in updates if u.get("update_number") is not None})
    if nums:
        missing = [n for n in range(nums[0], nums[-1] + 1) if n not in set(nums)]
        if missing:
            label = ", ".join(f"#{n}" for n in missing[:10])
            gaps.append(f"Issue numbers absent from UKMTO archive: {label}.")
    early_partial = [u["update_number"] for u in updates if len(u.get("areas") or {}) < 9]
    if early_partial:
        gaps.append(
            f"Early issues (Update #{min(early_partial)}–#{max(early_partial)}) predated the full 9-area table; only explicitly stated areas are plotted."
        )
    return gaps


def _download_and_parse_update(entry: dict[str, Any], deadline: float | None = None) -> dict[str, Any]:
    pdf_url = entry["pdf_url"]
    # Try primary URL; fall back to sccd host if www.ukmto.org fails
    urls = [pdf_url]
    if "://www.ukmto.org/" in pdf_url:
        urls.append(pdf_url.replace("://www.ukmto.org/", "://sccd.royalnavy.mod.uk/", 1))
    last_exc: Exception | None = None
    pdf_bytes: bytes | None = None
    for url in urls:
        try:
            pdf_bytes = _http_request(url, timeout=25.0, retries=2, deadline=deadline)
            if pdf_bytes and pdf_bytes.startswith(b"%PDF"):
                break
            raise ValueError(f"Non-PDF payload from {url}")
        except Exception as exc:
            last_exc = exc
            pdf_bytes = None
    if pdf_bytes is None:
        raise last_exc if last_exc is not None else RuntimeError(f"Failed downloading {pdf_url}")

    parsed = parse_jmic_pdf_bytes(
        pdf_bytes,
        fallback_date=entry.get("issue_date") or None,
        fallback_update=entry.get("update_number"),
    )
    entry_num = entry.get("update_number")
    entry_date = entry.get("issue_date") or ""
    pdf_num = parsed.get("update_number")
    pdf_date = parsed.get("date") or ""
    # Some JMIC PDFs (e.g. Update 46) carry a stale cover-page template header
    # ("Update 034 ... 19 April"); when the PDF header disagrees with UKMTO's
    # catalog update number, prefer the catalog's update_number and issue_date.
    if entry_num is not None and pdf_num is not None and int(pdf_num) != int(entry_num):
        update_num = int(entry_num)
        pub_date = entry_date or pdf_date
    else:
        update_num = pdf_num or entry_num
        pub_date = pdf_date or entry_date
    return {
        "update_number": update_num,
        "date": pub_date,
        "reference": entry.get("reference") or f"Update {update_num}",
        "pdf_url": pdf_url,
        "overall_level": parsed.get("overall_level"),
        "parse_mode": parsed.get("parse_mode"),
        "areas": parsed.get("areas") or {},
    }


def _merge_prev_cached_history(
    updates_by_num: dict[int, dict[str, Any]],
    prev_cached: dict[str, Any] | None,
) -> None:
    """Recover updates stored in previous data.json when local history file is behind."""
    if not isinstance(prev_cached, dict):
        return
    prev_hist = prev_cached.get("history")
    if not isinstance(prev_hist, list):
        return
    prev_areas_latest = {
        a["key"]: a for a in (prev_cached.get("areas") or []) if isinstance(a, dict) and a.get("key")
    }
    latest_num = prev_cached.get("update_number")
    for row in prev_hist:
        if not isinstance(row, dict):
            continue
        num = row.get("update_number")
        if num is None or int(num) in updates_by_num:
            continue
        levels = row.get("levels")
        if not isinstance(levels, dict):
            continue
        areas: dict[str, dict[str, Any]] = {}
        for k, lvl_num in levels.items():
            lvl_name = LEVEL_NUM_TO_NAME.get(int(lvl_num)) if isinstance(lvl_num, (int, float)) else normalize_level(lvl_num)
            if not lvl_name:
                continue
            reason = ""
            if latest_num is not None and int(num) == int(latest_num) and k in prev_areas_latest:
                reason = str(prev_areas_latest[k].get("reason") or "")
            areas[k] = {"level": lvl_name, "reason": reason, "jmic_name": AREA_BY_KEY.get(k, {}).get("jmic_name", k)}
        updates_by_num[int(num)] = {
            "update_number": int(num),
            "date": str(row.get("date") or ""),
            "reference": f"Update {num}",
            "pdf_url": prev_cached.get("pdf_url") if int(num) == latest_num else "",
            "overall_level": row.get("overall_level"),
            "parse_mode": "cached",
            "areas": areas,
        }


def build_jmic_metric(
    history_doc: dict[str, Any],
    *,
    fallback_tag: str | None = None,
) -> dict[str, Any]:
    """Build the dashboard metric dict from persisted JMIC history."""
    raw_updates = [
        u for u in (history_doc.get("updates") or [])
        if isinstance(u, dict) and u.get("update_number") is not None and u.get("date")
    ]
    raw_updates.sort(key=lambda u: (int(u["update_number"]), str(u["date"])))
    if not raw_updates:
        raise ValueError("No parsed JMIC updates available")

    # Trim history window to last ~370 days from the latest update date
    latest = raw_updates[-1]
    try:
        cutoff = (date.fromisoformat(str(latest["date"])[:10]) - timedelta(days=370)).isoformat()
        updates = [u for u in raw_updates if str(u["date"])[:10] >= cutoff]
    except ValueError:
        updates = raw_updates

    latest = updates[-1]
    prev_update = updates[-2] if len(updates) >= 2 else None
    latest_num = int(latest["update_number"])
    latest_date = str(latest["date"])[:10]
    prev_num = int(prev_update["update_number"]) if prev_update else None
    prev_date = str(prev_update["date"])[:10] if prev_update else None

    latest_areas_map = latest.get("areas") or {}
    if not latest_areas_map:
        raise ValueError(f"Latest JMIC Update #{latest_num} parsed zero area threat levels")

    areas_out: list[dict[str, Any]] = []
    turning_areas: list[str] = []

    for spec in AREAS:
        key = spec["key"]
        cur_entry = latest_areas_map.get(key) or {}
        cur_level = normalize_level(cur_entry.get("level"))
        cur_num = LEVEL_META[cur_level]["num"] if cur_level else None

        # Previous level: strictly from the immediately preceding Update if present;
        # otherwise look back to the most recent prior Update containing this area.
        prev_level: str | None = None
        if prev_update is not None:
            prev_level = normalize_level(((prev_update.get("areas") or {}).get(key) or {}).get("level"))
        if prev_level is None:
            for prior in reversed(updates[:-1]):
                cand = normalize_level(((prior.get("areas") or {}).get(key) or {}).get("level"))
                if cand:
                    prev_level = cand
                    break
        prev_lvl_num = LEVEL_META[prev_level]["num"] if prev_level else None

        if cur_num is None or prev_lvl_num is None:
            change_dir = "unknown"
            arrow = "—"
        elif cur_num > prev_lvl_num:
            change_dir = "up"
            arrow = "↑"
        elif cur_num < prev_lvl_num:
            change_dir = "down"
            arrow = "↓"
        else:
            change_dir = "unchanged"
            arrow = "→"

        # Key turning signal: Strait of Hormuz or Gulf of Oman downgrading from Severe to Substantial
        is_turning = bool(spec["pinned"] and prev_level == "Severe" and cur_level == "Substantial")
        if is_turning:
            turning_areas.append(key)

        areas_out.append({
            "key": key,
            "name_zh": spec["name_zh"],
            "short_zh": spec["short_zh"],
            "name_en": spec["name_en"],
            "jmic_name": cur_entry.get("jmic_name") or spec["jmic_name"],
            "pinned": spec["pinned"],
            "color": spec["color"],
            "level": cur_level or "Unknown",
            "level_num": cur_num,
            "prob": LEVEL_META[cur_level]["prob"] if cur_level else "?",
            "desc_zh": LEVEL_META[cur_level]["desc_zh"] if cur_level else "未知",
            "desc_en": LEVEL_META[cur_level]["desc_en"] if cur_level else "Unknown",
            "level_color": LEVEL_META[cur_level]["color"] if cur_level else "#8b95b5",
            "prev_level": prev_level or "Unknown",
            "prev_level_num": prev_lvl_num,
            "change": change_dir,
            "arrow": arrow,
            "turning_signal": is_turning,
            "update_number": latest_num,
            "as_of": latest_date,
            "reason": str(cur_entry.get("reason") or ""),
        })

    # Compact 1-year history array for step charts in data.json
    chart_history: list[dict[str, Any]] = []
    for u in updates:
        u_areas = u.get("areas") or {}
        levels_map: dict[str, int] = {}
        for k, v in u_areas.items():
            lvl = normalize_level(v.get("level") if isinstance(v, dict) else v)
            if lvl and k in AREA_BY_KEY:
                levels_map[k] = LEVEL_META[lvl]["num"]
        if not levels_map:
            # Early updates (#1-#10) with overall Critical only
            ov = normalize_level(u.get("overall_level"))
            if not ov:
                continue
            ov_num = LEVEL_META[ov]["num"]
            chart_history.append({
                "date": str(u["date"])[:10],
                "update_number": int(u["update_number"]),
                "value": ov_num,
                "overall_level": ov,
                "levels": {},
            })
            continue
        pinned_nums = [levels_map[k] for k in PINNED_KEYS if k in levels_map]
        headline_v = max(pinned_nums) if pinned_nums else max(levels_map.values())
        chart_history.append({
            "date": str(u["date"])[:10],
            "update_number": int(u["update_number"]),
            "value": headline_v,
            "overall_level": normalize_level(u.get("overall_level")) or LEVEL_NUM_TO_NAME[max(levels_map.values())],
            "levels": levels_map,
        })

    hormuz = next(a for a in areas_out if a["key"] == "strait_of_hormuz")
    oman = next(a for a in areas_out if a["key"] == "gulf_of_oman")
    pinned_vals = [a["level_num"] for a in (hormuz, oman) if a["level_num"] is not None]
    headline_num = max(pinned_vals) if pinned_vals else (
        LEVEL_META[latest["overall_level"]]["num"] if latest.get("overall_level") in LEVEL_META else 3
    )
    prev_pinned_vals = [a["prev_level_num"] for a in (hormuz, oman) if a["prev_level_num"] is not None]
    prev_headline_num = max(prev_pinned_vals) if prev_pinned_vals else headline_num
    overall_level = normalize_level(latest.get("overall_level")) or LEVEL_NUM_TO_NAME[headline_num]
    overall_color = LEVEL_META[overall_level]["color"]

    source = f"UKMTO JMIC Advisory Update #{latest_num}"
    if fallback_tag:
        source = f"{source} ({fallback_tag} fallback)"

    sub_zh = f"Update #{latest_num} · 荷莫茲 {hormuz['level']} ({hormuz['prob']}) · 阿曼灣 {oman['level']} ({oman['prob']})"
    sub_en = f"Update #{latest_num} · Hormuz {hormuz['level']} ({hormuz['prob']}) · Gulf of Oman {oman['level']} ({oman['prob']})"

    metric: dict[str, Any] = {
        "key": "jmic",
        "category": "commodities",
        "symbol": f"JMIC #{latest_num}",
        "name_zh": "JMIC 海域威脅等級",
        "name_en": "JMIC MARITIME THREAT LEVELS",
        "kanji": "海",
        "unit": "/5",
        "decimals": 0,
        "color": overall_color,
        "value": headline_num,
        "prev_value": prev_headline_num,
        "change": headline_num - prev_headline_num,
        "change_pct": 0.0,
        "high_period": max((p["value"] for p in chart_history), default=headline_num),
        "low_period": min((p["value"] for p in chart_history), default=headline_num),
        "display_override": f"{overall_level.upper()} ({LEVEL_META[overall_level]['prob']})",
        "sub_label": sub_zh,
        "sub_label_en": sub_en,
        "as_of": latest_date,
        "update_number": latest_num,
        "prev_update_number": prev_num,
        "prev_as_of": prev_date,
        "overall_level": overall_level,
        "overall_prob": LEVEL_META[overall_level]["prob"],
        "pdf_url": latest.get("pdf_url") or "",
        "page_url": JMIC_PAGE_URL,
        "turning_signal": bool(turning_areas),
        "turning_areas": turning_areas,
        "areas": areas_out,
        "levels_scale": [
            {"name": name, **LEVEL_META[name]} for name in LEVEL_ORDER
        ],
        "latest_ad_hoc": history_doc.get("latest_ad_hoc"),
        "gaps_zh": _compute_gaps(updates),
        "gaps_en": _compute_gaps_en(updates),
        "updates_count": len(updates),
        "coverage_start": str(updates[0]["date"])[:10],
        "source": source,
        "status": "ok",
        "chart_style": "step",
        "history": chart_history,
    }
    if fallback_tag:
        metric["fallback"] = fallback_tag
    return metric


def fetch_jmic(
    prev_cached: dict[str, Any] | None = None,
    *,
    history_path: Path = HISTORY_FILE,
    timeout: float = 95.0,
    max_backfill_per_run: int = 130,
) -> dict[str, Any]:
    """Fetch UKMTO JMIC products, incrementally parse new PDFs, persist history, and build metric."""
    deadline = time.monotonic() + float(timeout)
    history_doc = load_jmic_history(history_path)
    updates_by_num: dict[int, dict[str, Any]] = {
        int(u["update_number"]): u
        for u in (history_doc.get("updates") or [])
        if isinstance(u, dict) and u.get("update_number") is not None
    }
    _merge_prev_cached_history(updates_by_num, prev_cached)

    discovered, latest_ad_hoc, fallback_tag = discover_jmic_products(days_back=370, deadline=deadline)
    if not discovered:
        raise RuntimeError("No JMIC Advisory Update PDFs discovered")

    # Download newest first so latest + previous update are always fetched even if deadline is tight.
    pending = [
        entry for entry in reversed(discovered)
        if int(entry["update_number"]) not in updates_by_num
        or (
            updates_by_num[int(entry["update_number"])].get("parse_mode") == "cached"
            and entry["update_number"] >= discovered[-2]["update_number"]
        )
    ][:max_backfill_per_run]

    latest_num = int(discovered[-1]["update_number"])
    latest_error: Exception | None = None

    if pending:
        # Always fetch the newest update first synchronously (or with small pool) so we know immediately if latest fails.
        workers = min(8, max(1, len(pending)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            fut_map = {
                ex.submit(_download_and_parse_update, entry, deadline): entry
                for entry in pending
            }
            for fut in as_completed(fut_map):
                entry = fut_map[fut]
                try:
                    parsed = fut.result()
                    if parsed.get("update_number") is not None:
                        updates_by_num[int(parsed["update_number"])] = parsed
                except Exception as exc:
                    if int(entry["update_number"]) == latest_num:
                        latest_error = exc

    if latest_num not in updates_by_num and latest_error is not None:
        raise RuntimeError(f"Failed to download/parse latest JMIC Update #{latest_num}: {latest_error}")

    ordered_updates = [updates_by_num[n] for n in sorted(updates_by_num)]
    history_doc["schema_version"] = 1
    history_doc["source_page"] = JMIC_PAGE_URL
    history_doc["area_mapping"] = dict(AREA_MAPPING)
    history_doc["updates"] = ordered_updates
    history_doc["gaps"] = _compute_gaps_en(ordered_updates)
    if latest_ad_hoc:
        history_doc["latest_ad_hoc"] = latest_ad_hoc
    save_jmic_history(history_doc, history_path)

    return build_jmic_metric(history_doc, fallback_tag=fallback_tag)
