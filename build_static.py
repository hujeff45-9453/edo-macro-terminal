"""
Static Site & PWA Builder for GitHub Pages (Edo Macro Terminal)
- Fetches all 17 live macro indicators via data_fetcher.py
- Generates docs/index.html (pre-hydrated for instant frame-0 load)
- Generates docs/data.json (for on-demand sync checks)
- Generates docs/manifest.json, docs/sw.js, docs/icon.svg, docs/icon-192.png, docs/icon-512.png
  so Android Chrome (e.g. POCO F9 Ultra) can install it as a standalone full-screen App!
"""

from __future__ import annotations

import json
import math
import struct
import time
import zlib
from pathlib import Path
from typing import Any

from data_fetcher import fetch_all_metrics

ROOT = Path(__file__).parent
STATIC_DIR = ROOT / "static"
DOCS_DIR = ROOT / "docs"
REFRESH_INTERVAL_SECONDS = 12 * 60 * 60  # 12 hours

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
    "description": "17 項即時宏觀金融與市場情緒指標看板（每 12 小時自動更新）",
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

SERVICE_WORKER_JS = """const CACHE_NAME = 'edo-macro-v1';
self.addEventListener('install', (e) => {
  self.skipWaiting();
});
self.addEventListener('activate', (e) => {
  e.waitUntil(self.clients.claim());
});
// Network-first so mobile always sees the freshest 12h data, fallback to cache offline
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


def build() -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    print("[BuildStatic] Fetching all 17 live market indicators...")
    data: dict[str, Any] = fetch_all_metrics()
    now_ts = time.time()

    envelope = {
        "ok": True,
        "static_mode": True,
        "is_refreshing": False,
        "refresh_interval_seconds": REFRESH_INTERVAL_SECONDS,
        "next_refresh_ts": now_ts + REFRESH_INTERVAL_SECONDS,
        "server_ts": now_ts,
        "payload": data,
    }

    # 1. data.json
    json_str = json.dumps(envelope, ensure_ascii=False)
    (DOCS_DIR / "data.json").write_text(json_str, encoding="utf-8")

    # 2. Pre-hydrated index.html
    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    init_json = json_str.replace("</", "<\\/")
    html_out = html_src.replace("/*__INITIAL_DATA__*/null", init_json)
    (DOCS_DIR / "index.html").write_text(html_out, encoding="utf-8")

    # 3. PWA assets (manifest, service worker, icons, .nojekyll)
    (DOCS_DIR / "manifest.json").write_text(json.dumps(MANIFEST_JSON, ensure_ascii=False, indent=2), encoding="utf-8")
    (DOCS_DIR / "sw.js").write_text(SERVICE_WORKER_JS, encoding="utf-8")
    (DOCS_DIR / "icon.svg").write_text(ODA_MOKKO_SVG, encoding="utf-8")
    _write_png(DOCS_DIR / "icon-192.png", 192)
    _write_png(DOCS_DIR / "icon-512.png", 512)
    (DOCS_DIR / ".nojekyll").write_text("", encoding="utf-8")

    print(f"[BuildStatic] Done! Built docs/ with {len(data['order'])} metrics | Updated: {data['updated_at']} | Errors: {data['errors']}")


if __name__ == "__main__":
    build()
