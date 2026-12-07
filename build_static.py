"""
Static Site & PWA Builder for GitHub Pages (Edo Macro Terminal)
- Fetches live macro indicators via data_fetcher.py
- Generates docs/index.html (pre-hydrated for instant frame-0 load)
- Generates docs/data.json (for on-demand sync checks)
- Generates docs/manifest.json, docs/sw.js, docs/icon.svg, docs/icon-192.png, docs/icon-512.png
  so Android Chrome (e.g. POCO F9 Ultra) can install it as a standalone full-screen App!
"""

from __future__ import annotations

import copy
import json
import math
import os
import struct
import time
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from data_fetcher import _derived, fetch_metrics
from refresh_plan import (
    ORDER,
    POLL_SECONDS,
    clean_refresh_id,
    due_keys,
    iso_utc,
    materially_changed,
    metrics_of,
    next_poll_ts,
)

ROOT = Path(__file__).parent
STATIC_DIR = ROOT / "static"
DOCS_DIR = ROOT / "docs"
REFRESH_INTERVAL_SECONDS = POLL_SECONDS

ODA_MOKKO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <radialGradient id="bg" cx="50%" cy="50%" r="55%">
      <stop offset="0%" stop-color="#1a0814"/>
      <stop offset="65%" stop-color="#070510"/>
      <stop offset="100%" stop-color="#030308"/>
    </radialGradient>
    <filter id="glow" x="-30%" y="-30%" width="160%" height="160%">
      <feGaussianBlur stdDeviation="6" result="b"/>
      <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
    </filter>
  </defs>
  <rect width="512" height="512" rx="108" fill="url(#bg)"/>
  <circle cx="256" cy="256" r="222" fill="none" stroke="#ffb800" stroke-width="8" stroke-opacity="0.7" filter="url(#glow)"/>
  <g transform="translate(256,256) scale(4.4)" filter="url(#glow)">
    <g fill="rgba(255, 184, 0, 0.16)" stroke="#ffb800" stroke-width="2.6">
      <path d="M-12,-18 C-20,-39 20,-39 12,-18" transform="rotate(0)"/>
      <path d="M-12,-18 C-20,-39 20,-39 12,-18" transform="rotate(72)"/>
      <path d="M-12,-18 C-20,-39 20,-39 12,-18" transform="rotate(144)"/>
      <path d="M-12,-18 C-20,-39 20,-39 12,-18" transform="rotate(216)"/>
      <path d="M-12,-18 C-20,-39 20,-39 12,-18" transform="rotate(288)"/>
    </g>
    <g fill="none" stroke="#ff3366" stroke-width="1.9">
      <path d="M-8,-15 C-14,-29 14,-29 8,-15" transform="rotate(0)"/>
      <path d="M-8,-15 C-14,-29 14,-29 8,-15" transform="rotate(72)"/>
      <path d="M-8,-15 C-14,-29 14,-29 8,-15" transform="rotate(144)"/>
      <path d="M-8,-15 C-14,-29 14,-29 8,-15" transform="rotate(216)"/>
      <path d="M-8,-15 C-14,-29 14,-29 8,-15" transform="rotate(288)"/>
    </g>
    <g fill="#ffb800">
      <polygon points="0,-16 -2.4,-29 2.4,-29" transform="rotate(36)"/>
      <polygon points="0,-16 -2.4,-29 2.4,-29" transform="rotate(108)"/>
      <polygon points="0,-16 -2.4,-29 2.4,-29" transform="rotate(180)"/>
      <polygon points="0,-16 -2.4,-29 2.4,-29" transform="rotate(252)"/>
      <polygon points="0,-16 -2.4,-29 2.4,-29" transform="rotate(324)"/>
    </g>
    <circle cx="0" cy="0" r="14.5" fill="#070510" stroke="#ffb800" stroke-width="2.2"/>
    <g fill="#ff2a6d" stroke="#ffe599" stroke-width="0.9">
      <path d="M0,-11 Q4.5,-5.5 0,0 Q-4.5,-5.5 0,-11 Z" transform="rotate(0)"/>
      <path d="M0,-11 Q4.5,-5.5 0,0 Q-4.5,-5.5 0,-11 Z" transform="rotate(90)"/>
      <path d="M0,-11 Q4.5,-5.5 0,0 Q-4.5,-5.5 0,-11 Z" transform="rotate(180)"/>
      <path d="M0,-11 Q4.5,-5.5 0,0 Q-4.5,-5.5 0,-11 Z" transform="rotate(270)"/>
    </g>
    <circle cx="0" cy="0" r="2.8" fill="#ffd700"/>
  </g>
</svg>
"""

MANIFEST_JSON = {
    "name": "市場指標 // Macro Terminal",
    "short_name": "市場指標",
    "description": "宏觀指標看板。即時報價可在頁面上更新；日／週／月序列在來源公布後檢查。",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    "orientation": "portrait-primary",
    "background_color": "#030308",
    "theme_color": "#030308",
    "icons": [
        {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        {"src": "icon.svg", "sizes": "any", "type": "image/svg+xml"},
    ],
}

SERVICE_WORKER_JS = """const CACHE_NAME = 'edo-macro-v2';
self.addEventListener('install', (e) => {
  self.skipWaiting();
});
self.addEventListener('activate', (e) => {
  e.waitUntil(self.clients.claim());
});
// Network-first so an installed app sees the latest data.json, then cache if offline
self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;
  e.respondWith(
    fetch(e.request)
      .then((res) => {
        const clone = res.clone();
        caches.open(CACHE_NAME).then((c) => c.put(e.request, clone)).catch(() => {});
        return res;
      })
      .catch(() => caches.match(e.request))
  );
});
"""


def _write_png(path: Path, size: int) -> None:
    """Render a crisp glowing Oda Mokko (織田木瓜) RGBA PNG using pure Python stdlib."""
    cx = cy = size / 2.0
    scale = size / 100.0
    rows = bytearray()

    for py in range(size):
        rows.append(0)  # PNG filter type 0
        ny = (py - cy) / scale
        for px in range(size):
            nx = (px - cx) / scale
            r = math.hypot(nx, ny)
            theta = math.atan2(ny, nx)  # -pi..pi

            # Base obsidian radial glow background
            bg_glow = max(0.0, 1.0 - r / 52.0)
            red = 4.0 + 26.0 * (bg_glow ** 2)
            grn = 4.0 + 8.0 * (bg_glow ** 2)
            blu = 10.0 + 18.0 * (bg_glow ** 2)

            # Outer subtle gold crest ring (r ~ 44)
            d_ring = abs(r - 44.0)
            if d_ring < 3.5:
                a = math.exp(-(d_ring * d_ring) / 2.2)
                red += 255.0 * a * 0.85
                grn += 184.0 * a * 0.85
                blu += 15.0 * a * 0.5

            # 5-petal Mokko outer contour: polar rosette r_outer(theta)
            ang5 = (theta + math.pi / 2.0)
            lobe_wave = math.cos(5.0 * ang5)  # peaks at 5 petals
            # Outer gold scalloped contour
            r_outer = 30.5 + 6.5 * max(-0.35, lobe_wave)
            d_outer = abs(r - r_outer)
            if 13.5 < r < 40.5 and d_outer < 3.2:
                a = math.exp(-(d_outer * d_outer) / 2.0)
                red += 255.0 * a
                grn += 186.0 * a
                blu += 12.0 * a

            # Soft gold petal fill
            if 14.5 < r < r_outer:
                red += 42.0
                grn += 26.0
                blu += 4.0

            # Inner crimson scalloped contour
            r_inner = 23.0 + 4.8 * max(-0.35, lobe_wave)
            d_inner = abs(r - r_inner)
            if 13.5 < r < 31.0 and d_inner < 2.6:
                a = math.exp(-(d_inner * d_inner) / 1.5)
                red += 255.0 * a
                grn += 45.0 * a
                blu += 105.0 * a

            # 5 Gaku sepals between petals (at troughs of cos(5*ang5))
            if 14.5 < r < 29.0 and lobe_wave < -0.92:
                sep = min(1.0, (-0.92 - lobe_wave) / 0.06)
                red += 245.0 * sep
                grn += 178.0 * sep
                blu += 10.0 * sep

            # Center dark medallion + gold inner ring (r = 14)
            if r < 14.2:
                red, grn, blu = 8.0, 6.0, 16.0
            d_mid = abs(r - 14.2)
            if d_mid < 2.4:
                a = math.exp(-(d_mid * d_mid) / 1.4)
                red += 255.0 * a
                grn += 184.0 * a
                blu += 15.0 * a

            # Center 4-petal Karahana-bishi (唐花菱)
            if r < 12.2:
                diamond = abs(math.cos(2.0 * theta))
                r_karahana = 4.2 + 6.8 * (diamond ** 1.6)
                if r <= r_karahana:
                    red = 255.0
                    grn = 42.0 + 30.0 * (1.0 - r / 12.0)
                    blu = 109.0
            if r < 3.0:
                red, grn, blu = 255.0, 215.0, 40.0

            rows.append(min(255, int(red)))
            rows.append(min(255, int(grn)))
            rows.append(min(255, int(blu)))
            rows.append(255)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def _pages_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return ""
    owner, name = repo.split("/", 1)
    return f"https://{owner}.github.io/{name}/data.json"


def _read_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists() or path.stat().st_size == 0:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _download_json(url: str) -> dict[str, Any] | None:
    if not url:
        return None
    bust = url + ("&" if "?" in url else "?") + f"t={int(time.time())}"
    try:
        req = urllib.request.Request(
            bust,
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache", "User-Agent": "edo-macro-terminal"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[BuildStatic] Could not download published data.json: {exc}")
        return None


def _payload_of(doc: dict[str, Any] | None) -> dict[str, Any]:
    if not doc:
        return {}
    payload = doc.get("payload")
    if isinstance(payload, dict) and isinstance(payload.get("metrics"), dict):
        return payload
    if isinstance(doc.get("metrics"), dict):
        return doc
    return {}


def _stamp(payload: dict[str, Any]) -> float:
    try:
        return float(payload.get("updated_ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def _load_state(path: Path) -> dict[str, str]:
    doc = _read_json(path)
    if not isinstance(doc, dict):
        return {}
    return {str(key): str(value) for key, value in doc.items() if isinstance(value, str)}


def _save_state(path: Path, state: dict[str, str]) -> None:
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _rebase(
    local: dict[str, Any],
    remote: dict[str, Any],
    mode: str,
    fetched: set[str],
    changed: list[str],
    requested_id: str,
) -> dict[str, Any]:
    """Overlay this run onto a data.json that landed while we were fetching."""
    merged = copy.deepcopy(remote)
    remote_metrics = merged.setdefault("metrics", {})
    local_metrics = local.get("metrics") or {}
    if mode == "full":
        for key in fetched:
            if key in local_metrics:
                remote_metrics[key] = local_metrics[key]
        merged["derived"] = _derived(remote_metrics)
        merged["updated_at"] = local.get("updated_at")
        merged["updated_ts"] = local.get("updated_ts")
        merged["refresh_id"] = requested_id or local.get("refresh_id")
        merged["refresh_mode"] = "full"
        merged["errors"] = local.get("errors") or {}
        merged["order"] = local.get("order") or list(ORDER)
        merged["live_keys"] = local.get("live_keys")
        merged["fomc_decision_dates"] = local.get("fomc_decision_dates")
        return merged
    for key in changed:
        if key in local_metrics:
            remote_metrics[key] = local_metrics[key]
    if changed:
        merged["derived"] = _derived(remote_metrics)
        merged["updated_at"] = local.get("updated_at")
        merged["updated_ts"] = local.get("updated_ts")
        if not (remote.get("refresh_mode") == "full" and _stamp(remote) >= _stamp(local)):
            merged["refresh_id"] = local.get("refresh_id")
            merged["refresh_mode"] = "due"
    return merged


def _write_site(envelope: dict[str, Any]) -> None:
    json_str = json.dumps(envelope, ensure_ascii=False)
    (DOCS_DIR / "data.json").write_text(json_str, encoding="utf-8")
    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    init_json = json_str.replace("</", "<\\/")
    (DOCS_DIR / "index.html").write_text(
        html_src.replace("/*__INITIAL_DATA__*/null", init_json),
        encoding="utf-8",
    )
    (DOCS_DIR / "manifest.json").write_text(json.dumps(MANIFEST_JSON, ensure_ascii=False, indent=2), encoding="utf-8")
    (DOCS_DIR / "sw.js").write_text(SERVICE_WORKER_JS, encoding="utf-8")
    (DOCS_DIR / "icon.svg").write_text(ODA_MOKKO_SVG, encoding="utf-8")
    _write_png(DOCS_DIR / "icon-192.png", 192)
    _write_png(DOCS_DIR / "icon-512.png", 512)
    (DOCS_DIR / ".nojekyll").write_text("", encoding="utf-8")
    skip_flag = DOCS_DIR / ".skip-deploy"
    if skip_flag.exists():
        skip_flag.unlink()


def build() -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    mode = os.environ.get("REFRESH_MODE", "due").strip().lower()
    if mode not in {"due", "full"}:
        mode = "due"
    force_site = os.environ.get("FORCE_SITE_BUILD") == "1"
    try:
        requested_id = clean_refresh_id(os.environ.get("REFRESH_ID"))
    except ValueError as exc:
        print(f"[BuildStatic] Ignoring refresh_id ({exc})")
        requested_id = ""

    previous_path = Path(os.environ["PREVIOUS_DATA_PATH"]) if os.environ.get("PREVIOUS_DATA_PATH") else None
    state_path = Path(os.environ["REFRESH_STATE_PATH"]) if os.environ.get("REFRESH_STATE_PATH") else ROOT / "refresh-state.json"
    published_url = os.environ.get("PREVIOUS_DATA_URL") or _pages_url()
    on_actions = os.environ.get("GITHUB_ACTIONS") == "true"

    previous = _read_json(previous_path)
    if previous is None and on_actions and published_url:
        previous = _download_json(published_url)
    prev_payload = _payload_of(previous)
    state = _load_state(state_path)
    doc_for_due = previous if previous and previous.get("payload") else {"payload": prev_payload}

    if mode == "full" or not prev_payload.get("metrics"):
        keys = list(ORDER)
    else:
        keys = due_keys(doc_for_due, now, state)
    print(f"[BuildStatic] mode={mode} force_site={force_site} due={','.join(keys) if keys else '-'}")

    skip_flag = DOCS_DIR / ".skip-deploy"
    if mode != "full" and not keys and not force_site:
        skip_flag.write_text("nothing due\n", encoding="utf-8")
        print("[BuildStatic] Nothing due. Skipping Pages deploy.")
        return

    if keys:
        base = prev_payload if prev_payload.get("metrics") else None
        data = fetch_metrics(None if len(keys) == len(ORDER) else keys, base)
    else:
        data = copy.deepcopy(prev_payload)
    fetched = set(data.pop("fetched_keys", []) or [])
    if mode == "full" and len(fetched) < 10:
        raise SystemExit(
            f"Full refresh only received {len(fetched)} of {len(ORDER)} metrics: {data.get('errors')}"
        )
    old_metrics = metrics_of(prev_payload)
    changed = [key for key in fetched if materially_changed(old_metrics.get(key), (data.get("metrics") or {}).get(key))]
    if keys:
        checked = iso_utc(now)
        for key in keys:
            state[key] = checked
        _save_state(state_path, state)

    data_changed = mode == "full" or bool(changed)
    if not data_changed and prev_payload:
        data["updated_at"] = prev_payload.get("updated_at", data.get("updated_at"))
        data["updated_ts"] = prev_payload.get("updated_ts", data.get("updated_ts"))
        data["refresh_id"] = prev_payload.get("refresh_id") or f"due-{now.strftime('%Y%m%dT%H%M%SZ')}"
        data["refresh_mode"] = prev_payload.get("refresh_mode") or "due"
    elif mode == "full":
        data["refresh_id"] = requested_id or f"full-{now.strftime('%Y%m%dT%H%M%SZ')}"
        data["refresh_mode"] = "full"
    else:
        data["refresh_id"] = f"due-{now.strftime('%Y%m%dT%H%M%SZ')}"
        data["refresh_mode"] = "due"

    if on_actions and published_url:
        remote_payload = _payload_of(_download_json(published_url))
        if remote_payload and _stamp(remote_payload) > _stamp(prev_payload) + 0.5:
            print("[BuildStatic] Rebasing onto a newer published data.json")
            data = _rebase(data, remote_payload, mode, fetched, changed, requested_id)
            if mode != "full":
                data_changed = data_changed or _stamp(data) > _stamp(prev_payload)

    if mode != "full" and not data_changed and not force_site:
        skip_flag.write_text("unchanged\n", encoding="utf-8")
        print("[BuildStatic] No metric advanced. Skipping Pages deploy.")
        return

    envelope = {
        "ok": True,
        "static_mode": True,
        "is_refreshing": False,
        "refresh_interval_seconds": REFRESH_INTERVAL_SECONDS,
        "next_refresh_ts": next_poll_ts(now),
        "server_ts": time.time(),
        "refresh_id": data.get("refresh_id"),
        "refresh_mode": data.get("refresh_mode"),
        "payload": data,
    }
    _write_site(envelope)
    print(
        f"[BuildStatic] Done | mode={data.get('refresh_mode')} id={data.get('refresh_id')} "
        f"changed={','.join(changed) or '-'} updated={data.get('updated_at')} errors={data.get('errors')}"
    )


if __name__ == "__main__":
    build()
