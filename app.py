"""
Edo Macro Terminal - Local Desktop Stock Window Server
- Fetches all 7 live financial indicators immediately on startup
- Automatically re-fetches every 12 hours (43,200 seconds) in a background thread
- Supports on-demand manual refresh via /api/refresh
- Launches in standalone desktop app window mode (Edge / Chrome --app)
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from data_fetcher import fetch_all_metrics, load_cache

REFRESH_INTERVAL_SECONDS = 12 * 60 * 60  # 12 hours
STATIC_DIR = Path(__file__).parent / "static"

_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "data": None,
    "next_refresh_ts": 0.0,
    "is_refreshing": False,
}


def do_refresh() -> dict[str, Any]:
    with _state_lock:
        if _state["is_refreshing"] and _state["data"] is not None:
            return _state["data"]
        _state["is_refreshing"] = True

    try:
        data = fetch_all_metrics()
        with _state_lock:
            _state["data"] = data
            _state["next_refresh_ts"] = time.time() + REFRESH_INTERVAL_SECONDS
        return data
    finally:
        with _state_lock:
            _state["is_refreshing"] = False


def scheduler_loop() -> None:
    """Background daemon that refreshes live market data every 12 hours."""
    while True:
        with _state_lock:
            wait_sec = max(5.0, _state["next_refresh_ts"] - time.time())
        time.sleep(min(wait_sec, 60.0))
        with _state_lock:
            due = time.time() >= _state["next_refresh_ts"]
        if due:
            try:
                print("[EdoTerminal] 12-hour scheduled refresh triggered...")
                do_refresh()
            except Exception as exc:
                print(f"[EdoTerminal] Scheduled refresh error: {exc}")
                with _state_lock:
                    _state["next_refresh_ts"] = time.time() + 300.0  # retry in 5 min


def get_payload() -> dict[str, Any]:
    with _state_lock:
        data = _state["data"]
        next_ts = _state["next_refresh_ts"]
        refreshing = _state["is_refreshing"]
    return {
        "ok": data is not None,
        "is_refreshing": refreshing,
        "refresh_interval_seconds": REFRESH_INTERVAL_SECONDS,
        "next_refresh_ts": next_ts,
        "server_ts": time.time(),
        "payload": data,
    }


class TerminalHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output clean
        pass

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/index.html":
            index_file = STATIC_DIR / "index.html"
            if not index_file.exists():
                self._send_bytes(b"Missing static/index.html", "text/plain; charset=utf-8", 404)
                return
            html_text = index_file.read_text(encoding="utf-8")
            init_json = json.dumps(get_payload(), ensure_ascii=False).replace("</", "<\\/")
            html_text = html_text.replace("/*__INITIAL_DATA__*/null", init_json)
            self._send_bytes(html_text.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/data":
            body = json.dumps(get_payload(), ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8")
            return

        if path == "/api/refresh":
            do_refresh()
            body = json.dumps(get_payload(), ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8")
            return

        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", 404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/refresh":
            do_refresh()
            body = json.dumps(get_payload(), ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8")
            return
        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", 404)


def pick_port(preferred: int = 18680) -> int:
    for port in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
        except OSError:
            continue
    return preferred


def open_app_window(url: str) -> None:
    """Open as a frameless-style dedicated desktop stock window using Edge or Chrome."""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge") or "",
        shutil.which("chrome") or "",
    ]
    for exe in candidates:
        if exe and os.path.exists(exe):
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1480,920"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except Exception:
                continue
    webbrowser.open(url)


def main() -> None:
    no_browser = "--no-browser" in sys.argv

    # Load cached data first if present, then immediately fetch fresh live data on startup
    cached = load_cache()
    if cached:
        with _state_lock:
            _state["data"] = cached

    print("[EdoTerminal] Fetching live macro market data on startup...")
    try:
        do_refresh()
    except Exception as exc:
        print(f"[EdoTerminal] Initial refresh warning: {exc}")
        with _state_lock:
            _state["next_refresh_ts"] = time.time() + REFRESH_INTERVAL_SECONDS

    t = threading.Thread(target=scheduler_loop, daemon=True)
    t.start()

    port = pick_port(18680)
    server = ThreadingHTTPServer(("127.0.0.1", port), TerminalHandler)
    url = f"http://127.0.0.1:{port}/"
    print(f"[EdoTerminal] Running at {url} (Auto-refresh every 12 hours)")
    print("[EdoTerminal] Press Ctrl+C to stop.")

    if not no_browser:
        threading.Timer(0.4, lambda: open_app_window(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[EdoTerminal] Shutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
