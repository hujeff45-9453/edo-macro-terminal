"""Last-updated date freshness coloring. No network."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def _extract_helpers() -> str:
    failed = re.search(r"const liveRefreshFailedKeys = new Set\(\);", HTML)
    helpers = re.search(
        r"function metricLastOkIso\([\s\S]*?\n\}\n\n"
        r"function metricIsStale\([\s\S]*?\n\}\n\n"
        r"function metricHasFetchError\([\s\S]*?\n\}\n\n"
        r"function metricIsWarn\([\s\S]*?\n\}\n\n"
        r"function metricAsOfDate\([\s\S]*?\n\}\n\n"
        r"function metricAsOfIsFresh\([\s\S]*?\n\}\n\n"
        r"function metricAsOfHtml\([\s\S]*?\n\}\n\n"
        r"function paintAsOfEl\([\s\S]*?\n\}",
        HTML,
    )
    if not failed or not helpers:
        raise AssertionError("as_of freshness helpers missing from index.html")
    return failed.group(0) + "\n" + helpers.group(0)


def _run_js(cases):
    helpers = _extract_helpers()
    script = f"""
{helpers}
function esc(s) {{
  return String(s ?? "").replace(/[&<>"']/g, ch => ({{
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }})[ch]);
}}
function t(key) {{ return key; }}
function metricWarnLabel(m) {{
  if (m && m.status === "stale") return "stale";
  if (m && m.stale) return "lagging";
  return "fetchErrShort";
}}
function metricWarnTooltip(m) {{ return ""; }}
const cases = {json.dumps(cases)};
const out = cases.map(row => {{
  liveRefreshFailedKeys.clear();
  if (row.failedKey) liveRefreshFailedKeys.add(row.failedKey);
  const fresh = metricAsOfIsFresh(row.metric, row.key);
  const html = metricAsOfHtml(row.metric, row.key, row.dateText);
  return {{ fresh, html, green: html.includes("asof-fresh"), gray: html.includes("asof-idle"), warn: html.includes("stale-asof") }};
}});
process.stdout.write(JSON.stringify(out));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(script)
        path = fh.name
    try:
        proc = subprocess.run(["node", path], check=True, capture_output=True, text=True)
    finally:
        Path(path).unlink(missing_ok=True)
    return json.loads(proc.stdout)


class AsOfFreshTests(unittest.TestCase):
    def test_helpers_and_theme_css_exist(self):
        self.assertIn("function metricAsOfIsFresh(", HTML)
        self.assertIn("function metricAsOfHtml(", HTML)
        self.assertIn("function paintAsOfEl(", HTML)
        self.assertIn(".asof-fresh", HTML)
        self.assertIn('[data-theme="sumi"] .asof-fresh', HTML)
        self.assertIn("#146b45", HTML)
        self.assertIn("metricAsOfHtml(m, key)", HTML)
        self.assertIn('metricAsOfHtml(m, "liq_score")', HTML)
        self.assertIn('metricAsOfHtml(m, "dealer_gex", dataDate)', HTML)
        self.assertIn('metricAsOfHtml(m, "spx_breadth_50", dataDate)', HTML)
        self.assertIn('metricAsOfHtml(m, "jmic")', HTML)
        self.assertIn("paintAsOfEl(inspDate, m, selectedKey)", HTML)
        self.assertIn('paintAsOfEl(liqAsof, m, "liq_score"', HTML)

    def test_primary_source_fetched_fresh_is_green(self):
        got = _run_js([{
            "key": "fed",
            "metric": {
                "key": "fed",
                "as_of": "2026-12-19",
                "value": 3.89,
                "status": "ok",
                "source": "FRED",
            },
        }])[0]
        self.assertTrue(got["fresh"])
        self.assertTrue(got["green"])
        self.assertFalse(got["gray"])
        self.assertIn("2026-12-19", got["html"])

    def test_secondary_fallback_source_fetched_fresh_is_green(self):
        got = _run_js([{
            "key": "tga",
            "metric": {
                "key": "tga",
                "as_of": "2026-12-18",
                "value": 902.9,
                "status": "ok",
                "stale": False,
                "fallback": "alfred",
                "source": "ALFRED",
            },
        }])[0]
        self.assertTrue(got["fresh"])
        self.assertTrue(got["green"])
        self.assertFalse(got["gray"])

        news = _run_js([{
            "key": "bofa_bb",
            "metric": {
                "key": "bofa_bb",
                "as_of": "2026-12-18",
                "value": 6.1,
                "status": "ok",
                "fallback": "bing_news",
                "cadence": "weekly",
            },
        }])[0]
        self.assertTrue(news["fresh"])
        self.assertTrue(news["green"])

    def test_weekly_and_monthly_latest_official_data_is_green(self):
        weekly = _run_js([{
            "key": "aaii",
            "metric": {
                "key": "aaii",
                "as_of": "2026-12-17",
                "value": 42.1,
                "status": "ok",
                "cadence": "weekly",
                "stale": False,
            },
        }])[0]
        monthly = _run_js([{
            "key": "margin_debt",
            "metric": {
                "key": "margin_debt",
                "as_of": "2026-11",
                "value": 1448.4,
                "status": "ok",
                "cadence": "monthly",
            },
        }])[0]
        self.assertTrue(weekly["fresh"])
        self.assertTrue(weekly["green"])
        self.assertTrue(monthly["fresh"])
        self.assertTrue(monthly["green"])

    def test_stale_or_failed_fetch_stays_gray_or_warn(self):
        stale = _run_js([{
            "key": "wti",
            "metric": {
                "key": "wti",
                "as_of": "2026-12-04",
                "value": 83.15,
                "status": "ok",
                "stale": True,
            },
        }])[0]
        failed = _run_js([{
            "key": "gold",
            "metric": {
                "key": "gold",
                "as_of": "2026-12-18",
                "value": 2650.0,
                "status": "ok",
                "fetch_error": {"at": "2026-12-22T03:00:00Z", "msg": "timeout"},
            },
        }])[0]
        status_stale = _run_js([{
            "key": "bofa_bb",
            "metric": {
                "key": "bofa_bb",
                "as_of": "2026-12-11",
                "value": 6.1,
                "status": "stale",
            },
        }])[0]
        live_fail = _run_js([{
            "key": "vix",
            "failedKey": "vix",
            "metric": {
                "key": "vix",
                "as_of": "2026-12-19",
                "value": 18.2,
                "status": "ok",
            },
        }])[0]
        self.assertFalse(stale["fresh"])
        self.assertFalse(stale["green"])
        self.assertTrue(stale["warn"])
        self.assertFalse(failed["fresh"])
        self.assertFalse(failed["green"])
        self.assertTrue(failed["warn"])
        self.assertFalse(status_stale["fresh"])
        self.assertFalse(status_stale["green"])
        self.assertFalse(live_fail["fresh"])
        self.assertFalse(live_fail["green"])
        self.assertTrue(live_fail["gray"])


if __name__ == "__main__":
    unittest.main()
