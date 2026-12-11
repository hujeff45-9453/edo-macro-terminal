"""Unit tests for JMIC maritime threat level parser, discovery fallbacks, and cadence. No network."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import data_fetcher
import jmic
from refresh_plan import (
    JMIC_CHECK_GAP,
    ORDER,
    SPECS,
    annotate,
    is_due,
    iso_utc,
    lag,
    materially_changed,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_121 = ROOT / "tests" / "fixtures" / "jmic_update_121.pdf"
HISTORY_JSON = ROOT / "data" / "jmic_history.json"
UTC = timezone.utc


class JmicRealPdfFixtureTests(unittest.TestCase):
    def test_parse_real_update_121_pdf(self):
        self.assertTrue(FIXTURE_121.exists(), f"Missing fixture {FIXTURE_121}")
        parsed = jmic.parse_jmic_pdf_bytes(FIXTURE_121.read_bytes())

        self.assertEqual(parsed["update_number"], 121)
        self.assertEqual(parsed["date"], "2026-12-10")
        self.assertEqual(parsed["overall_level"], "Severe")
        self.assertEqual(parsed["parse_mode"], "table")

        expected_levels = {
            "strait_of_hormuz": "Severe",
            "gulf_of_oman": "Substantial",
            "persian_gulf": "Substantial",
            "arabian_sea": "Moderate",
            "gulf_of_aden": "Substantial",
            "bab_el_mandeb": "Substantial",
            "somalia": "Moderate",
            "northern_red_sea": "Moderate",
            "eastern_med": "Low",
        }
        areas = parsed["areas"]
        self.assertEqual(set(areas.keys()), set(expected_levels.keys()))
        for key, expected_lvl in expected_levels.items():
            self.assertEqual(areas[key]["level"], expected_lvl, f"Mismatch for {key}")
            self.assertTrue(areas[key]["reason"], f"Expected non-empty reason for {key}")
            self.assertLessEqual(len(areas[key]["reason"]), 170)


class JmicParserVariantsTests(unittest.TestCase):
    def test_grouped_historical_table_maps_to_constituent_areas(self):
        sample = """
        Joint Maritime Information Center
        Update 037 to JMIC Advisory Note: 01 March - 26 April 2026
        Regional Threat Level: CRITICAL
        Region Threat Level Notes
        Arabian Gulf / Strait of Hormuz CRITICAL Mining and UAV hazard remains elevated.
        Gulf of Oman / Arabian Sea CRITICAL Active blockade enforcement continues.
        Bab el-Mandeb / Gulf of Aden / Southern Red Sea MODERATE Commercial transits steady.
        Somali Coast / Somali Basin SUBSTANTIAL Pirate Action Group skiff sightings reported.
        Northern Red Sea / Suez Canal MODERATE Normal Suez Canal operations continue.
        Eastern Mediterranean MODERATE Localized GNSS interference reported.
        JMIC Regional Threat Levels
        """
        parsed = jmic.parse_jmic_pdf_text(sample)
        self.assertEqual(parsed["update_number"], 37)
        self.assertEqual(parsed["date"], "2026-04-26")
        self.assertEqual(parsed["parse_mode"], "table")
        self.assertEqual(parsed["areas"]["persian_gulf"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["strait_of_hormuz"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["gulf_of_oman"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["arabian_sea"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["bab_el_mandeb"]["level"], "Moderate")
        self.assertEqual(parsed["areas"]["gulf_of_aden"]["level"], "Moderate")
        self.assertEqual(parsed["areas"]["somalia"]["level"], "Substantial")
        self.assertEqual(parsed["areas"]["northern_red_sea"]["level"], "Moderate")
        self.assertEqual(parsed["areas"]["eastern_med"]["level"], "Moderate")

    def test_prose_fallback_for_early_updates(self):
        sample = """
        Update 011 to JMIC Advisory Note: 01 March - 11 March 2026
        Overall Maritime Risk Level: CRITICAL
        The maritime threat environment across the Arabian Gulf, Strait of Hormuz, and Gulf of Oman remains CRITICAL.
        The situation across the Red Sea, Bab el-Mandeb Strait, and Gulf of Aden remains at a substantial threat level.
        """
        parsed = jmic.parse_jmic_pdf_text(sample)
        self.assertEqual(parsed["parse_mode"], "prose")
        self.assertEqual(parsed["areas"]["strait_of_hormuz"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["gulf_of_oman"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["persian_gulf"]["level"], "Critical")
        self.assertEqual(parsed["areas"]["bab_el_mandeb"]["level"], "Substantial")
        self.assertEqual(parsed["areas"]["gulf_of_aden"]["level"], "Substantial")

    def test_outlook_fallback_when_table_missing(self):
        sample = """
        Update 130 to JMIC Advisory Note: 01 March - 20 December 2026
        5A. Arabian Gulf
        The threat level remains SUBSTANTIAL following recent naval patrols.
        5B. Strait of Hormuz
        The threat level has been downgraded to SUBSTANTIAL as attacks subside.
        5C. Gulf of Oman
        The threat level remains MODERATE with no new strikes.
        5D. Arabian Sea
        The threat level remains MODERATE across open waters.
        5E. Gulf of Aden
        The threat level remains SUBSTANTIAL due to piracy activity.
        ANNEXES
        """
        parsed = jmic.parse_jmic_pdf_text(sample)
        self.assertEqual(parsed["parse_mode"], "outlook")
        self.assertEqual(parsed["areas"]["strait_of_hormuz"]["level"], "Substantial")
        self.assertEqual(parsed["areas"]["gulf_of_oman"]["level"], "Moderate")
        self.assertEqual(parsed["areas"]["persian_gulf"]["level"], "Substantial")


class JmicTurningSignalAndMetricTests(unittest.TestCase):
    def _make_update(self, num: int, dt: str, levels: dict[str, str]) -> dict:
        return {
            "update_number": num,
            "date": dt,
            "reference": f"Update {num}",
            "pdf_url": f"https://www.ukmto.org/-/media/ukmto/products/update-{num}.pdf",
            "overall_level": "Severe",
            "parse_mode": "table",
            "areas": {k: {"level": v, "reason": f"Note {k} #{num}", "jmic_name": k} for k, v in levels.items()},
        }

    def test_turning_signal_triggers_on_hormuz_or_oman_severe_to_substantial(self):
        u1 = self._make_update(
            121,
            "2026-12-10",
            {"strait_of_hormuz": "Severe", "gulf_of_oman": "Substantial", "persian_gulf": "Severe"},
        )
        u2 = self._make_update(
            122,
            "2026-12-13",
            {"strait_of_hormuz": "Substantial", "gulf_of_oman": "Substantial", "persian_gulf": "Substantial"},
        )
        metric = jmic.build_jmic_metric({"updates": [u1, u2]})
        self.assertTrue(metric["turning_signal"])
        self.assertEqual(metric["turning_areas"], ["strait_of_hormuz"])

        by_key = {a["key"]: a for a in metric["areas"]}
        self.assertTrue(by_key["strait_of_hormuz"]["turning_signal"])
        self.assertEqual(by_key["strait_of_hormuz"]["change"], "down")
        self.assertEqual(by_key["strait_of_hormuz"]["arrow"], "↓")
        self.assertEqual(by_key["strait_of_hormuz"]["prob"], "~50%")
        # Non-pinned persian_gulf moving Severe->Substantial must not trigger pinned turning_signal
        self.assertFalse(by_key["persian_gulf"]["turning_signal"])
        # Pinned areas come first
        self.assertEqual([a["key"] for a in metric["areas"][:2]], ["strait_of_hormuz", "gulf_of_oman"])

    def test_turning_signal_does_not_trigger_on_upgrade_to_substantial(self):
        u1 = self._make_update(119, "2026-12-03", {"strait_of_hormuz": "Severe", "gulf_of_oman": "Moderate"})
        u2 = self._make_update(120, "2026-12-06", {"strait_of_hormuz": "Severe", "gulf_of_oman": "Substantial"})
        metric = jmic.build_jmic_metric({"updates": [u1, u2]})
        self.assertFalse(metric["turning_signal"])
        self.assertEqual(metric["turning_areas"], [])
        by_key = {a["key"]: a for a in metric["areas"]}
        self.assertEqual(by_key["gulf_of_oman"]["change"], "up")
        self.assertEqual(by_key["gulf_of_oman"]["arrow"], "↑")


class JmicDiscoveryFallbackTests(unittest.TestCase):
    def test_extract_product_folder_id_from_next_data(self):
        html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"pageProps":{"layoutData":{"sitecore":{"route":{"placeholders":'
            '{"main":[{"fields":{"productFolder":{"id":"11111111-2222-3333-4444-555555555555"}}}]}}}}}}}'
            "</script></html>"
        )
        self.assertEqual(jmic.extract_product_folder_id(html), "11111111-2222-3333-4444-555555555555")

    def test_html_pdf_fallback_scans_advisory_update_links(self):
        html = """
        <html><body>
          <a href="/-/media/ukmto/products/jmic-weekly-dashboard.pdf">Weekly Dashboard</a>
          <a href="/-/media/ukmto/products/update-121-jmic-advisory-note-10-dec.pdf">Update 121 JMIC Advisory Note</a>
        </body></html>
        """
        links = jmic.extract_pdf_links_from_html(html)
        self.assertEqual(len(links), 1)
        self.assertIn("update-121", links[0]["pdfUrl"])

        # Simulate both Sitecore API hosts failing so discover_jmic_products falls back to HTML scan
        def fake_req(url, **kwargs):
            if url == jmic.JMIC_PAGE_URL:
                return html.encode("utf-8")
            raise RuntimeError("Sitecore API unreachable")

        with mock.patch.object(jmic, "_http_request", side_effect=fake_req):
            numbered, _adhoc, fallback = jmic.discover_jmic_products()
        self.assertEqual(fallback, "ukmto_html_pdf_scan")
        self.assertEqual(len(numbered), 1)
        self.assertEqual(numbered[0]["update_number"], 121)

    def test_stale_pdf_cover_header_defers_to_catalog_update_number(self):
        # Update 46 had "Update 034 ... 19 April" left on its cover page
        entry = {
            "update_number": 46,
            "issue_date": "2026-05-17",
            "reference": "Update 046 JMIC Advisory Note 17 May",
            "pdf_url": "https://www.ukmto.org/-/media/ukmto/products/update-046.pdf",
        }
        fake_parsed = {
            "update_number": 34,
            "date": "2026-04-19",
            "overall_level": "Critical",
            "parse_mode": "table",
            "areas": {"strait_of_hormuz": {"level": "Critical", "reason": "test", "jmic_name": "Strait of Hormuz"}},
        }
        with mock.patch.object(jmic, "_http_request", return_value=b"%PDF-1.7 fake"), mock.patch.object(
            jmic, "parse_jmic_pdf_bytes", return_value=fake_parsed
        ):
            res = jmic._download_and_parse_update(entry)
        self.assertEqual(res["update_number"], 46)
        self.assertEqual(res["date"], "2026-05-17")


class JmicCadenceAndResilienceTests(unittest.TestCase):
    def test_jmic_in_order_and_daily_check_cadence(self):
        self.assertIn("jmic", ORDER)
        self.assertEqual(SPECS["jmic"].cadence, "weekly")

        now = datetime(2026, 12, 11, 21, 0, tzinfo=UTC)
        fresh = {
            "key": "jmic",
            "as_of": "2026-12-10",
            "value": 4,
            "status": "ok",
            "fetched_at": iso_utc(now - timedelta(hours=3)),
        }
        # Checked 3 hours ago -> not due yet, not stale
        self.assertFalse(is_due("jmic", fresh, now, {}))
        self.assertFalse(lag("jmic", fresh, now)[0])

        # Checked >= 12 hours ago -> due for daily UKMTO check, still not stale
        due_daily = dict(fresh, fetched_at=iso_utc(now - JMIC_CHECK_GAP - timedelta(minutes=5)))
        self.assertTrue(is_due("jmic", due_daily, now, {}))
        self.assertFalse(lag("jmic", due_daily, now)[0])

        # Older than 10 days -> stale
        old = dict(fresh, as_of="2026-11-25")
        self.assertTrue(lag("jmic", old, now)[0])
        self.assertTrue(is_due("jmic", old, now, {}))

    def test_jmic_failure_preserves_last_good_with_stale_and_fetch_error(self):
        prev_jmic = {
            "key": "jmic",
            "as_of": "2026-12-10",
            "update_number": 121,
            "value": 4,
            "status": "ok",
            "last_ok_at": "2026-12-10T18:00:00Z",
            "areas": [{"key": "strait_of_hormuz", "level": "Severe"}],
            "history": [],
        }
        with mock.patch.object(
            data_fetcher, "_tasks", return_value={"jmic": mock.Mock(side_effect=RuntimeError("UKMTO 503"))}
        ):
            out = data_fetcher.fetch_metrics(
                only=["jmic"],
                previous={"metrics": {"jmic": prev_jmic}, "errors": {}},
                timeout=5.0,
                retry_delay=0.0,
            )
        m = out["metrics"]["jmic"]
        self.assertEqual(m["update_number"], 121)
        self.assertEqual(m["value"], 4)
        self.assertTrue(m["stale"])
        self.assertIn("fetch_error", m)
        self.assertIn("UKMTO 503", m["fetch_error"]["msg"])
        self.assertEqual(m["last_ok_at"], "2026-12-10T18:00:00Z")
        self.assertIn("jmic", out["errors"])

    def test_materially_changed_detects_new_update_or_ad_hoc(self):
        a = {"as_of": "2026-12-10", "value": 4, "update_number": 121, "latest_ad_hoc": {"pdf_url": "a.pdf"}}
        b = {"as_of": "2026-12-10", "value": 4, "update_number": 122, "latest_ad_hoc": {"pdf_url": "a.pdf"}}
        c = {"as_of": "2026-12-10", "value": 4, "update_number": 121, "latest_ad_hoc": {"pdf_url": "b.pdf"}}
        self.assertTrue(materially_changed(a, b))
        self.assertTrue(materially_changed(a, c))

    def test_history_file_persistence_and_committed_integrity(self):
        self.assertTrue(HISTORY_JSON.exists(), "Committed data/jmic_history.json must exist")
        doc = jmic.load_jmic_history(HISTORY_JSON)
        updates = doc.get("updates") or []
        self.assertGreaterEqual(len(updates), 100)
        nums = [u["update_number"] for u in updates]
        self.assertEqual(len(nums), len(set(nums)))
        self.assertEqual(nums, sorted(nums))
        dates = [u["date"] for u in updates]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(updates[-1]["update_number"], 121)

        # Round-trip save/load in temp directory
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td) / "jmic_history.json"
            jmic.save_jmic_history(doc, tmp_path)
            reloaded = jmic.load_jmic_history(tmp_path)
            self.assertEqual(len(reloaded["updates"]), len(updates))

        # Verify build_jmic_metric works directly on committed history
        metric = jmic.build_jmic_metric(doc)
        self.assertEqual(metric["update_number"], 121)
        self.assertEqual(len(metric["areas"]), 9)
        self.assertFalse(metric["turning_signal"])
        annotate(metric, datetime(2026, 12, 11, 21, 0, tzinfo=UTC), fetched=True)
        self.assertFalse(metric["stale"])
        self.assertEqual(metric["cadence"], "weekly")


if __name__ == "__main__":
    unittest.main()
