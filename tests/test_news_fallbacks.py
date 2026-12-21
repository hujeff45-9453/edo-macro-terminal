"""News-snippet fallback guards. No network.

The live Pages payload on 2026-12-21 had bofa_bb at 9.4 dated 2026-12-19
(source: Bing News fallback) after a real 5.6 print on 2026-12-18.
Change was +3.8, +67.86%. The 9.4 figure is the January 2026 hyper-bull
print, repeated in later articles.
"""

from __future__ import annotations

import html
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import data_fetcher
from data_fetcher import (
    _bofa_bing_news_readings,
    _bofa_google_news_readings,
    _extract_bofa_reading,
    fetch_bofa_bull_bear,
    fetch_insider_ratio,
    fetch_metrics,
)
from refresh_plan import (
    bofa_metric_needs_repair,
    is_due,
    iso_utc,
    materially_changed,
    sanitize_bofa_history,
)

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]

# History copied from the Pages data.json that was serving 9.4.
PUBLISHED_HISTORY = [
    {"date": "2026-05-26", "value": 8.0, "high": 8.0, "low": 8.0},
    {"date": "2026-08-14", "value": 8.3, "high": 8.3, "low": 8.3},
    {"date": "2026-09-18", "value": 8.2, "high": 8.2, "low": 8.2},
    {"date": "2026-10-08", "value": 8.1, "high": 8.1, "low": 8.1},
    {"date": "2026-10-15", "value": 7.4, "high": 7.4, "low": 7.4},
    {"date": "2026-10-16", "value": 7.4, "high": 7.4, "low": 7.4},
    {"date": "2026-11-20", "value": 7.1, "high": 7.1, "low": 7.1},
    {"date": "2026-12-06", "value": 6.5, "high": 6.5, "low": 6.5},
    {"date": "2026-12-11", "value": 6.1, "high": 6.1, "low": 6.1},
    {"date": "2026-12-12", "value": 6.1, "high": 6.1, "low": 6.1},
    {"date": "2026-12-13", "value": 6.1, "high": 6.1, "low": 6.1},
    {"date": "2026-12-18", "value": 5.6, "high": 5.6, "low": 5.6},
    {"date": "2026-12-19", "value": 9.4, "high": 9.4, "low": 9.4},
]

JANUARY_RECAP = (
    "BofA's Bull &amp; Bear Indicator climbed to 9.4 in January — a hyper-bull "
    "sell signal — before the latest Flow Show put it at 5.6."
)
JANUARY_ONLY = (
    "BofA's Bull & Bear Indicator climbed to 9.4 in January, a hyper-bull sell signal."
)


class _Clock(datetime):
    """2026-12-21 18:00 UTC. Dec 18 is 3 days old, still inside the 8-day window."""

    @classmethod
    def now(cls, tz=None):
        fixed = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)
        if tz is None:
            return fixed.replace(tzinfo=None)
        return fixed.astimezone(tz)


def _point(day: str, value: float) -> dict:
    return {"date": day, "value": value, "high": value, "low": value}


def _published_metric() -> dict:
    return {
        "key": "bofa_bb",
        "value": 9.4,
        "prev_value": 5.6,
        "change": 3.8,
        "change_pct": 67.86,
        "as_of": "2026-12-19",
        "source": "BofA Global Research (Flow Show, Bing News fallback)",
        "status": "ok",
        "fallback": "bing_news",
        "history": [dict(point) for point in PUBLISHED_HISTORY],
    }


def _rss_item(title: str, pub: str, description: str = "", link: str = "") -> str:
    link_xml = f"<link>{html.escape(link)}</link>" if link else ""
    return (
        "<item>"
        f"<title>{html.escape(title)}</title>"
        f"<pubDate>{pub}</pubDate>"
        f"<description>{description}</description>"
        f"{link_xml}"
        "</item>"
    )


def _rss(*items: str) -> bytes:
    return f"<rss><channel><title>feed</title>{''.join(items)}</channel></rss>".encode()


class BofaSnippetParsingTests(unittest.TestCase):
    def test_january_recap_keeps_the_current_print_not_9_4(self):
        # This is the sentence shape that used to return 9.4 (first number wins).
        reading = _extract_bofa_reading(JANUARY_RECAP, published="2026-12-19")
        self.assertEqual(reading, 5.6)

    def test_historical_only_snippet_is_not_a_reading(self):
        self.assertIsNone(_extract_bofa_reading(JANUARY_ONLY, published="2026-12-19"))

    def test_august_peak_then_latest_reading(self):
        text = (
            "The Bull & Bear Indicator rose from 9.4 to 9.7 in early August, "
            "its high for the year. The latest reading is 5.6."
        )
        self.assertEqual(_extract_bofa_reading(text, published="2026-12-19"), 5.6)

    def test_from_to_and_to_from_current_phrases(self):
        self.assertEqual(
            _extract_bofa_reading(
                "BofA Bull & Bear Indicator declined from 6.0 to 5.6, back in neutral.",
                published="2026-12-18",
            ),
            5.6,
        )
        self.assertEqual(
            _extract_bofa_reading(
                "The bank's bull & bear indicator only fell to 5.6 from 6.0.",
                published="2026-12-18",
            ),
            5.6,
        )

    def test_percent_near_the_name_is_not_the_gauge(self):
        text = (
            "Bull & Bear Indicator watchers note a 9.4% four-month bounce. "
            "The indicator fell from 6.0 to 5.6."
        )
        self.assertEqual(_extract_bofa_reading(text, published="2026-12-19"), 5.6)

    def test_hyphenated_name_and_october_print_still_parse(self):
        self.assertEqual(
            _extract_bofa_reading(
                "Bull-Bear Indicator declined from 6.0 to 5.6.",
                published="2026-12-19",
            ),
            5.6,
        )
        self.assertEqual(
            _extract_bofa_reading(
                "Bull & Bear Indicator fell to 7.4 from 8.1.",
                published="2026-10-16",
            ),
            7.4,
        )

    def test_bare_hit_without_a_date_still_extracts_for_the_guard_to_judge(self):
        # No month or year, so this can be a real print. The weekly step
        # check, not the parser, has to reject it when the prior print is 5.6.
        self.assertEqual(
            _extract_bofa_reading("Bull & Bear Indicator hit 9.4.", published="2026-12-19"),
            9.4,
        )


class BofaRssFallbackTests(unittest.TestCase):
    def test_bing_rss_does_not_date_the_january_9_4_to_dec_19(self):
        xml = _rss(
            _rss_item(
                "BofA breadth rule and the Bull & Bear Indicator",
                "Sat, 19 Dec 2026 05:17:00 GMT",
                JANUARY_RECAP,
            )
        )
        with mock.patch.object(data_fetcher, "_http_get", return_value=xml):
            readings = _bofa_bing_news_readings()
        self.assertEqual(readings, {"2026-12-19": 5.6})
        self.assertNotIn(9.4, readings.values())

    def test_bing_rss_drops_a_snippet_that_only_quotes_january(self):
        xml = _rss(
            _rss_item(
                "Remembering the hyper-bull print",
                "Sat, 19 Dec 2026 05:17:00 GMT",
                JANUARY_ONLY,
            )
        )
        with mock.patch.object(data_fetcher, "_http_get", return_value=xml):
            readings = _bofa_bing_news_readings()
        self.assertEqual(readings, {})

    def test_bing_article_body_skips_the_historical_peak(self):
        body = (
            "<p>The Bull & Bear Indicator hit 9.4 in January.</p>"
            "<p>This week's Bull & Bear Indicator fell to 5.6 from 6.0.</p>"
        )
        link = "http://www.bing.com/news/apiclick.aspx?url=https%3A%2F%2Fexample.com%2Fstory"
        xml = _rss(
            _rss_item(
                "Flow Show recap",
                "Sat, 19 Dec 2026 05:17:00 GMT",
                "No gauge figure in the snippet.",
                link,
            )
        )

        def fake_get(url, timeout=15, **_kwargs):
            if "bing.com/news/search" in url:
                return xml
            if "example.com" in url:
                return body.encode()
            raise RuntimeError(url)

        with mock.patch.object(data_fetcher, "_http_get", side_effect=fake_get):
            readings = _bofa_bing_news_readings()
        self.assertEqual(readings, {"2026-12-19": 5.6})

    def test_same_day_items_keep_the_first_reading(self):
        xml = _rss(
            _rss_item(
                "Bull & Bear Indicator fell to 5.6 from 6.0",
                "Fri, 18 Dec 2026 12:00:00 GMT",
            ),
            _rss_item(
                "Bull & Bear Indicator hit 9.4",
                "Fri, 18 Dec 2026 18:00:00 GMT",
            ),
        )
        with mock.patch.object(data_fetcher, "_http_get", return_value=xml):
            readings = _bofa_google_news_readings()
        self.assertEqual(readings, {"2026-12-18": 5.6})


class BofaSanityGuardTests(unittest.TestCase):
    def test_published_history_drops_the_9_4_spike_and_next_day_echoes(self):
        cleaned = sanitize_bofa_history(PUBLISHED_HISTORY)
        self.assertEqual(
            [(point["date"], point["value"]) for point in cleaned],
            [
                ("2026-05-26", 8.0),
                ("2026-08-14", 8.3),
                ("2026-09-18", 8.2),
                ("2026-10-08", 8.1),
                ("2026-10-15", 7.4),
                ("2026-11-20", 7.1),
                ("2026-12-06", 6.5),
                ("2026-12-11", 6.1),
                ("2026-12-18", 5.6),
            ],
        )
        again = sanitize_bofa_history(cleaned)
        self.assertEqual(
            [(point["date"], point["value"]) for point in again],
            [(point["date"], point["value"]) for point in cleaned],
        )

    def test_next_day_revision_updates_the_earlier_date(self):
        cleaned = sanitize_bofa_history(
            [_point("2026-12-18", 5.6), _point("2026-12-19", 5.9)]
        )
        self.assertEqual([(p["date"], p["value"]) for p in cleaned], [("2026-12-18", 5.9)])

    def test_next_day_move_above_the_revision_band_is_dropped(self):
        cleaned = sanitize_bofa_history(
            [_point("2026-12-18", 5.6), _point("2026-12-19", 6.0)]
        )
        self.assertEqual([(p["date"], p["value"]) for p in cleaned], [("2026-12-18", 5.6)])

    def test_weekly_step_boundary(self):
        allowed = sanitize_bofa_history(
            [_point("2026-12-18", 5.6), _point("2026-12-25", 7.6)]
        )
        rejected = sanitize_bofa_history(
            [_point("2026-12-18", 5.6), _point("2026-12-25", 7.7)]
        )
        self.assertEqual(allowed[-1]["value"], 7.6)
        self.assertEqual(rejected[-1]["date"], "2026-12-18")
        self.assertEqual(rejected[-1]["value"], 5.6)

    def test_seed_history_has_no_dec_19_point(self):
        dates = [point["date"] for point in data_fetcher._BOFA_SEED_HISTORY]
        self.assertNotIn("2026-12-19", dates)
        self.assertFalse(any(point["value"] == 9.4 for point in data_fetcher._BOFA_SEED_HISTORY))
        for path in (ROOT / "data").glob("*.json"):
            self.assertNotIn("bofa_bb", path.read_text(encoding="utf-8"))


class BofaFetchRepairTests(unittest.TestCase):
    def setUp(self):
        self.clock = mock.patch.object(data_fetcher, "datetime", _Clock)
        self.clock.start()

    def tearDown(self):
        self.clock.stop()

    def _fetch(self, google, bing, prev=None):
        with mock.patch.object(data_fetcher, "_bofa_google_news_readings", return_value=google), mock.patch.object(
            data_fetcher, "_bofa_bing_news_readings", return_value=bing
        ):
            return fetch_bofa_bull_bear(prev)

    def test_cached_9_4_is_purged_even_when_the_feeds_are_empty(self):
        metric = self._fetch({}, {}, _published_metric())
        self.assertEqual(metric["value"], 5.6)
        self.assertEqual(metric["as_of"], "2026-12-18")
        self.assertEqual(metric["prev_value"], 6.1)
        self.assertEqual(metric["change"], -0.5)
        self.assertEqual(metric["status"], "ok")
        self.assertNotIn("fallback", metric)
        self.assertNotIn("Bing News fallback", metric["source"])
        self.assertNotIn("seed", metric["source"])
        self.assertTrue(metric["sub_label"].startswith("中性區間"))
        self.assertNotIn("2026-12-19", [point["date"] for point in metric["history"]])
        self.assertNotIn(9.4, [point["value"] for point in metric["history"]])
        self.assertEqual(metric["high_period"], 8.3)

    def test_live_bing_9_4_and_stale_google_7_4_do_not_overwrite_5_6(self):
        # What the feeds were doing around the bad deploy: Google still had the
        # October print, Bing dated a 9.4 snippet to Dec 19.
        metric = self._fetch(
            {"2026-10-16": 7.4},
            {"2026-12-19": 9.4},
            _published_metric(),
        )
        self.assertEqual(metric["value"], 5.6)
        self.assertEqual(metric["as_of"], "2026-12-18")
        self.assertNotIn("2026-12-19", [point["date"] for point in metric["history"]])
        self.assertNotIn("2026-10-16", [point["date"] for point in metric["history"]])

    def test_next_day_echo_of_5_6_does_not_advance_as_of(self):
        prev = {
            "as_of": "2026-12-18",
            "value": 5.6,
            "status": "ok",
            "fallback": "bing_news",
            "history": PUBLISHED_HISTORY[:-1],
        }
        metric = self._fetch({}, {"2026-12-19": 5.6}, prev)
        self.assertEqual(metric["as_of"], "2026-12-18")
        self.assertEqual(metric["value"], 5.6)
        self.assertNotIn("2026-12-19", [point["date"] for point in metric["history"]])

    def test_bare_9_4_hit_is_rejected_by_the_step_guard(self):
        prev = {
            "as_of": "2026-12-18",
            "value": 5.6,
            "status": "ok",
            "source": "BofA Global Research (Flow Show)",
            "history": [_point("2026-12-11", 6.1), _point("2026-12-18", 5.6)],
        }
        metric = self._fetch({}, {"2026-12-19": 9.4}, prev)
        self.assertEqual(metric["value"], 5.6)
        self.assertEqual(metric["as_of"], "2026-12-18")
        week_later = self._fetch({}, {"2026-12-25": 9.4}, prev)
        self.assertEqual(week_later["value"], 5.6)
        self.assertEqual(week_later["as_of"], "2026-12-18")

    def test_real_weekly_print_is_accepted_from_bing(self):
        prev = {
            "as_of": "2026-12-18",
            "value": 5.6,
            "status": "ok",
            "source": "BofA Global Research (Flow Show)",
            "history": [_point("2026-12-11", 6.1), _point("2026-12-18", 5.6)],
        }
        metric = self._fetch({}, {"2026-12-25": 4.8}, prev)
        self.assertEqual(metric["as_of"], "2026-12-25")
        self.assertEqual(metric["value"], 4.8)
        self.assertEqual(metric["prev_value"], 5.6)
        self.assertEqual(metric["fallback"], "bing_news")
        self.assertIn("Bing News fallback", metric["source"])
        self.assertEqual(metric["status"], "ok")

    def test_pipeline_merge_repairs_the_pages_payload(self):
        previous = {"metrics": {"bofa_bb": _published_metric()}, "errors": {"bofa_bb": "old"}}
        with mock.patch.object(data_fetcher, "_bofa_google_news_readings", side_effect=RuntimeError("gnews")), mock.patch.object(
            data_fetcher, "_bofa_bing_news_readings", return_value={"2026-12-19": 9.4}
        ):
            payload = fetch_metrics(["bofa_bb"], previous, timeout=5.0, retry_delay=0.0)
        metric = payload["metrics"]["bofa_bb"]
        self.assertEqual(metric["value"], 5.6)
        self.assertEqual(metric["as_of"], "2026-12-18")
        self.assertNotIn("bofa_bb", payload["errors"])
        self.assertTrue(materially_changed(_published_metric(), metric))
        self.assertFalse(bofa_metric_needs_repair(metric))


class BofaDueRepairTests(unittest.TestCase):
    def test_corrupt_point_is_due_outside_the_window_and_inside_the_catch_up_gap(self):
        # Monday 13:00 ET, three days after the bad point. Not a Flow Show window,
        # and the series was attempted 15 minutes ago. It is still due.
        now = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)
        state = {"bofa_bb": iso_utc(now - timedelta(minutes=15))}
        corrupt = _published_metric()
        self.assertTrue(bofa_metric_needs_repair(corrupt))
        self.assertTrue(is_due("bofa_bb", corrupt, now, state))

        cleaned = sanitize_bofa_history(corrupt["history"])
        healthy = {
            "as_of": cleaned[-1]["date"],
            "value": cleaned[-1]["value"],
            "status": "ok",
            "history": cleaned,
        }
        self.assertFalse(bofa_metric_needs_repair(healthy))
        self.assertFalse(is_due("bofa_bb", healthy, now, state))


class InsiderHeadlineTests(unittest.TestCase):
    def setUp(self):
        self.clock = mock.patch.object(data_fetcher, "datetime", _Clock)
        self.clock.start()

    def tearDown(self):
        self.clock.stop()

    def _fetch(self, *titles: str, prev=None):
        xml = _rss(*(_rss_item(title, "Mon, 21 Dec 2026 12:00:00 GMT") for title in titles))
        with mock.patch.object(data_fetcher, "_http_get", return_value=xml):
            return fetch_insider_ratio(prev)

    def test_older_headline_listed_first_does_not_win(self):
        metric = self._fetch(
            "Insider Buy/Sell Ratio - USA Overall Market: 0.90 (Dec 2025)",
            "Insider Buy/Sell Ratio - USA Overall Market: 0.51 (Dec 2026)",
        )
        self.assertEqual(metric["value"], 0.51)
        self.assertEqual(metric["as_of"], "2026-12")
        december_2025 = next(point for point in metric["history"] if point["date"] == "2025-12-01")
        self.assertEqual(december_2025["value"], 0.29)

    def test_stale_month_with_a_wrong_number_does_not_overwrite_history(self):
        metric = self._fetch("Insider Buy/Sell Ratio - USA Overall Market: 0.90 (Dec 2025)")
        self.assertEqual(metric["value"], 0.51)
        december_2025 = next(point for point in metric["history"] if point["date"] == "2025-12-01")
        self.assertEqual(december_2025["value"], 0.29)

    def test_implausible_jump_is_rejected_and_a_later_good_headline_is_kept(self):
        rejected = self._fetch("Insider Buy/Sell Ratio - USA Overall Market: 1.80 (Dec 2026)")
        self.assertEqual(rejected["value"], 0.51)
        kept = self._fetch(
            "Insider Buy/Sell Ratio - USA Overall Market: 1.80 (Dec 2026)",
            "Insider Buy/Sell Ratio - USA Overall Market: 0.55 (Dec 2026)",
        )
        self.assertEqual(kept["value"], 0.55)
        self.assertEqual(kept["as_of"], "2026-12")

    def test_next_month_within_range_is_accepted_and_a_far_month_is_not(self):
        nxt = self._fetch("Insider Buy/Sell Ratio - USA Overall Market: 0.62 (Jan 2027)")
        self.assertEqual(nxt["as_of"], "2027-01")
        self.assertEqual(nxt["value"], 0.62)
        self.assertEqual(nxt["prev_value"], 0.51)
        far = self._fetch("Insider Buy/Sell Ratio - USA Overall Market: 0.62 (Feb 2027)")
        self.assertEqual(far["as_of"], "2026-12")
        self.assertEqual(far["value"], 0.51)


if __name__ == "__main__":
    unittest.main()
