"""
Static Site & PWA Builder for GitHub Pages (Edo Macro Terminal)
- Fetches live macro indicators via data_fetcher.py
- Generates docs/index.html (pre-hydrated for instant frame-0 load)
- Generates docs/data.json (for on-demand sync checks)
- Generates docs/manifest.json, docs/sw.js, and copies the Oda mokkō icons
  so Android Chrome (e.g. POCO F9 Ultra) can install it as a standalone full-screen App!
"""

from __future__ import annotations

import copy
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from data_fetcher import _derived, fetch_metrics
from refresh_plan import (
    LIVE_KEYS,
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

# Raster sizes of static/icon.svg (librsvg). The crest is 織田木瓜: five
# rounded lobes, the inner outline, and a center flower with stamens.
ICON_FILES = ("icon.svg", "icon-32.png", "icon-180.png", "icon-192.png", "icon-512.png")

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
        {"src": "icon-32.png", "sizes": "32x32", "type": "image/png", "purpose": "any"},
        {"src": "icon-180.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
        {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        {"src": "icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
    ],
}

SERVICE_WORKER_JS = """const CACHE_NAME = 'edo-macro-v11';
self.addEventListener('install', (e) => {
  self.skipWaiting();
});
self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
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


def _copy_icons() -> None:
    """Copy the SVG crest and the PNGs rasterized from it."""
    for name in ICON_FILES:
        src = STATIC_DIR / name
        if not src.exists():
            raise SystemExit(f"Missing {src}")
        (DOCS_DIR / name).write_bytes(src.read_bytes())


def _copy_static_extras() -> None:
    """Copy theme files that sit beside the HTML shell.

    The 水墨 painting is inline in index.html, which _write_site already emits.
    Any extra svg/png/css/js dropped in static/ (icons excluded) is copied so
    the built site and the service-worker cache can see it.
    """
    for src in STATIC_DIR.iterdir():
        if not src.is_file():
            continue
        if src.name in ICON_FILES or src.suffix.lower() == ".html":
            continue
        if src.suffix.lower() not in {".svg", ".png", ".webp", ".css", ".js"}:
            continue
        (DOCS_DIR / src.name).write_bytes(src.read_bytes())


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


def _newer_full_refresh(
    a: dict[str, Any] | None,
    b: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(a, dict) or not a.get("id"):
        return copy.deepcopy(b) if isinstance(b, dict) and b.get("id") else None
    if not isinstance(b, dict) or not b.get("id"):
        return copy.deepcopy(a)
    return copy.deepcopy(a if str(a.get("at") or "") >= str(b.get("at") or "") else b)


def _rebase(
    local: dict[str, Any],
    remote: dict[str, Any],
    mode: str,
    fetched: set[str],
    changed: list[str],
    requested_id: str,
    attempted: set[str] | None = None,
) -> dict[str, Any]:
    """Overlay this run onto a data.json that landed while we were fetching."""
    order_set = set(ORDER)
    merged = copy.deepcopy(remote)
    remote_metrics = merged.setdefault("metrics", {})
    for obsolete in [k for k in list(remote_metrics) if k not in order_set]:
        remote_metrics.pop(obsolete, None)
    local_metrics = local.get("metrics") or {}
    merged["order"] = list(ORDER)
    if mode == "full":
        for key in fetched:
            if key in local_metrics and key in order_set:
                remote_metrics[key] = local_metrics[key]
        for key in (attempted or set()):
            if key not in fetched and key in local_metrics and key in order_set:
                if local_metrics[key].get("fetch_error") and key in remote_metrics:
                    remote_metrics[key]["fetch_error"] = copy.deepcopy(local_metrics[key]["fetch_error"])
        merged["derived"] = _derived(remote_metrics)
        merged["updated_at"] = local.get("updated_at")
        merged["updated_ts"] = local.get("updated_ts")
        merged["refresh_id"] = requested_id or local.get("refresh_id")
        merged["refresh_mode"] = "full"
        merged["last_full_refresh"] = _newer_full_refresh(
            local.get("last_full_refresh"),
            remote.get("last_full_refresh"),
        )
        merged["errors"] = {k: v for k, v in (local.get("errors") or {}).items() if k in order_set}
        merged["live_keys"] = local.get("live_keys")
        merged["fomc_decision_dates"] = local.get("fomc_decision_dates")
        return merged

    for key in changed:
        if key in local_metrics and key in order_set:
            remote_metrics[key] = local_metrics[key]
    merged_errors = {k: v for k, v in (remote.get("errors") or {}).items() if k in order_set}
    local_errors = local.get("errors") or {}
    for key in fetched:
        merged_errors.pop(key, None)
        if key in remote_metrics:
            remote_metrics[key].pop("fetch_error", None)
    for key in (attempted or set()):
        if key in local_errors and key in order_set:
            merged_errors[key] = local_errors[key]
            if key in remote_metrics and key in local_metrics and local_metrics[key].get("fetch_error"):
                remote_metrics[key]["fetch_error"] = copy.deepcopy(local_metrics[key]["fetch_error"])
    merged["errors"] = merged_errors
    merged["last_full_refresh"] = _newer_full_refresh(
        remote.get("last_full_refresh"),
        local.get("last_full_refresh"),
    )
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
    _copy_icons()
    _copy_static_extras()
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
        order_set = set(ORDER)
        if isinstance(data.get("metrics"), dict):
            for obsolete in [k for k in list(data["metrics"]) if k not in order_set]:
                data["metrics"].pop(obsolete, None)
            data["order"] = list(ORDER)
            data["live_keys"] = list(LIVE_KEYS)
            data["derived"] = _derived(data["metrics"])
    fetched = set(data.pop("fetched_keys", []) or [])
    if mode == "full" and len(fetched) < 10:
        raise SystemExit(
            f"Full refresh only received {len(fetched)} of {len(ORDER)} metrics: {data.get('errors')}"
        )
    old_metrics = metrics_of(prev_payload)
    new_metrics = data.get("metrics") or {}
    changed = [key for key in fetched if materially_changed(old_metrics.get(key), new_metrics.get(key))]
    removed_obsolete = any(key not in set(ORDER) for key in old_metrics)
    errors_changed = (data.get("errors") or {}) != (prev_payload.get("errors") or {})
    stale_changed = any(
        materially_changed(old_metrics.get(key), new_metrics.get(key))
        for key in ORDER
        if key in new_metrics and key not in fetched
    )
    if keys:
        checked = iso_utc(now)
        for key in keys:
            state[key] = checked
        _save_state(state_path, state)

    prev_full = prev_payload.get("last_full_refresh")
    data_changed = mode == "full" or bool(changed) or errors_changed or stale_changed or removed_obsolete
    if not data_changed and prev_payload:
        data["updated_at"] = prev_payload.get("updated_at", data.get("updated_at"))
        data["updated_ts"] = prev_payload.get("updated_ts", data.get("updated_ts"))
        data["refresh_id"] = prev_payload.get("refresh_id") or f"due-{now.strftime('%Y%m%dT%H%M%SZ')}"
        data["refresh_mode"] = prev_payload.get("refresh_mode") or "due"
        if prev_full:
            data["last_full_refresh"] = copy.deepcopy(prev_full)
    elif mode == "full":
        data["refresh_id"] = requested_id or f"full-{now.strftime('%Y%m%dT%H%M%SZ')}"
        data["refresh_mode"] = "full"
        data["last_full_refresh"] = {"id": data["refresh_id"], "at": iso_utc(now)}
    else:
        data["refresh_id"] = f"due-{now.strftime('%Y%m%dT%H%M%SZ')}"
        data["refresh_mode"] = "due"
        if prev_full:
            data["last_full_refresh"] = copy.deepcopy(prev_full)

    if on_actions and published_url:
        remote_payload = _payload_of(_download_json(published_url))
        if remote_payload and _stamp(remote_payload) > _stamp(prev_payload) + 0.5:
            print("[BuildStatic] Rebasing onto a newer published data.json")
            data = _rebase(data, remote_payload, mode, fetched, changed, requested_id, attempted=set(keys))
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
        "last_full_refresh": data.get("last_full_refresh"),
        "payload": data,
    }
    _write_site(envelope)
    print(
        f"[BuildStatic] Done | mode={data.get('refresh_mode')} id={data.get('refresh_id')} "
        f"changed={','.join(changed) or '-'} updated={data.get('updated_at')} errors={data.get('errors')}"
    )


if __name__ == "__main__":
    build()
