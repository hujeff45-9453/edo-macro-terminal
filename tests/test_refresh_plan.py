"""Clock and publish-window tests. No network."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from data_fetcher import _effr_chart_history, _fill_missing_closes, build_sofr_iorb_history
from refresh_plan import (
    CATCHUP_GAP,
    ORDER,
    due_keys,
    is_due,
    iso_utc,
    last_published_trading_day,
    next_poll_ts,
)

UTC = timezone.utc


def _at(year, month, day, hour, minute, tz=UTC):
    return datetime(year, month, day, hour, minute, tzinfo=tz)


class NextPollTests(unittest.TestCase):
    def test_merge_at_0606_taipei_does_not_jump_twelve_hours(self):
        # 2026-12-07 06:06:33 Asia/Taipei == 2026-12-06 22:06:33 UTC.
        # The old code stored now+12h, which became 18:06 Taipei and skipped
        # the morning window. The grid stays on the next :30.
        now = datetime(2026, 12, 6, 22, 6, 33, tzinfo=UTC)
        nxt = datetime.fromtimestamp(next_poll_ts(now), tz=UTC)
        as_taipei = nxt.astimezone(timezone(timedelta(hours=8)))
        self.assertEqual(as_taipei.strftime("%Y-%m-%d %H:%M"), "2026-12-07 06:30")
        self.assertNotEqual(as_taipei.hour, 18)
        self.assertGreater(next_poll_ts(now), now.timestamp())
        self.assertEqual(next_poll_ts(now) % (30 * 60), 0)

    def test_exact_boundary_moves_to_the_following_slot(self):
        now = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
        nxt = datetime.fromtimestamp(next_poll_ts(now), tz=UTC)
        self.assertEqual(nxt.strftime("%H:%M"), "00:30")


class LiveDueTests(unittest.TestCase):
    def test_wti_due_after_globex_reopen_when_snapshot_is_old(self):
        # Sunday 2026-12-06 20:52 ET, Globex has been open since 18:00.
        now = _at(2026, 12, 7, 1, 52)
        metric = {"key": "wti", "as_of": "2026-12-04", "value": 83.15}
        self.assertTrue(is_due("wti", metric, now, {}))

    def test_wti_not_due_when_fetched_recently(self):
        now = _at(2026, 12, 7, 1, 52)
        metric = {
            "key": "wti",
            "as_of": "2026-12-06",
            "value": 84.07,
            "fetched_at": iso_utc(now - timedelta(minutes=10)),
        }
        self.assertFalse(is_due("wti", metric, now, {}))

    def test_wti_not_due_on_saturday(self):
        now = _at(2026, 12, 5, 18, 0)
        metric = {"key": "wti", "as_of": "2026-12-04", "value": 83.15}
        self.assertFalse(is_due("wti", metric, now, {}))

    def test_wti_closed_after_friday_settlement(self):
        # Friday 2026-12-04 18:30 ET == 23:30 UTC. The week is over until Sunday 18:00.
        now = _at(2026, 12, 4, 23, 30)
        metric = {"key": "wti", "as_of": "2026-12-04", "value": 83.15}
        self.assertFalse(is_due("wti", metric, now, {}))

    def test_uso_and_vix_closed_sunday_evening(self):
        now = _at(2026, 12, 7, 1, 52)
        for key in ("uso", "vix", "vix3m", "us10y"):
            self.assertFalse(
                is_due(key, {"key": key, "as_of": "2026-12-04", "value": 1}, now, {}),
                key,
            )


class OfficialDueTests(unittest.TestCase):
    def test_effr_sunday_matches_the_thursday_print_already_published(self):
        # Friday 09:00 ET publishes Thursday's rate. Sunday should not refetch.
        now = _at(2026, 12, 7, 1, 52)
        metric = {"as_of": "2026-12-03", "value": 3.89}
        self.assertFalse(is_due("fed", metric, now, {}))

    def test_effr_monday_morning_before_the_print_is_not_due(self):
        # Monday 08:32 ET. Friday's EFFR is published at ~09:00.
        now = _at(2026, 12, 7, 13, 32)  # 08:32 ET
        metric = {"as_of": "2026-12-03", "value": 3.89}
        self.assertFalse(is_due("fed", metric, now, {}))

    def test_effr_monday_after_0900_catches_friday(self):
        now = _at(2026, 12, 7, 15, 10)  # 10:10 ET
        metric = {"as_of": "2026-12-03", "value": 3.89}
        self.assertTrue(is_due("fed", metric, now, {}))

    def test_treasury_sunday_is_behind_friday_but_backs_off_after_a_check(self):
        now = _at(2026, 12, 7, 1, 52)
        metric = {"as_of": "2026-12-03", "value": 4.86}
        self.assertTrue(is_due("us2y", metric, now, {}))
        state = {"us2y": iso_utc(now - timedelta(minutes=30))}
        self.assertFalse(is_due("us2y", metric, now, state))
        state = {"us2y": iso_utc(now - CATCHUP_GAP - timedelta(minutes=1))}
        self.assertTrue(is_due("us2y", metric, now, state))

    def test_treasury_not_due_once_friday_is_in_hand(self):
        now = _at(2026, 12, 7, 1, 52)
        metric = {"as_of": "2026-12-04", "value": 4.9}
        self.assertFalse(is_due("us2y", metric, now, {}))

    def test_aaii_current_week_is_not_due_on_monday(self):
        now = _at(2026, 12, 7, 13, 32)
        metric = {"as_of": "2026-12-02", "value": 8.0}
        self.assertFalse(is_due("aaii", metric, now, {}))

    def test_aaii_thursday_window_polls_for_the_new_week(self):
        # Thursday 2026-12-10 09:00 ET.
        now = _at(2026, 12, 10, 14, 0)
        metric = {"as_of": "2026-12-02", "value": 8.0}
        self.assertTrue(is_due("aaii", metric, now, {}))

    def test_naaim_not_due_when_stockcharts_stamp_is_current(self):
        now = _at(2026, 12, 7, 13, 32)
        metric = {"as_of": "2026-12-04", "value": 48.6}
        self.assertFalse(is_due("naaim", metric, now, {}))

    def test_margin_october_is_current_on_dec_7(self):
        now = _at(2026, 12, 7, 13, 32)
        metric = {"as_of": "2026-10", "value": 1448.4}
        self.assertFalse(is_due("margin_debt", metric, now, {}))

    def test_margin_third_week_polls_for_november(self):
        now = _at(2026, 12, 18, 15, 0)
        metric = {"as_of": "2026-10", "value": 1448.4}
        self.assertTrue(is_due("margin_debt", metric, now, {}))

    def test_insider_current_month_is_not_due(self):
        now = _at(2026, 12, 7, 13, 32)
        metric = {"as_of": "2026-12", "value": 0.52}
        self.assertFalse(is_due("insider_ratio", metric, now, {}))

    def test_bofa_stale_reading_is_catch_up(self):
        now = _at(2026, 12, 7, 13, 32)
        metric = {"as_of": "2026-11-20", "value": 7.1}
        self.assertTrue(is_due("bofa_bb", metric, now, {}))
        state = {"bofa_bb": iso_utc(now - timedelta(minutes=15))}
        self.assertFalse(is_due("bofa_bb", metric, now, state))

    def test_cboe_friday_file_is_not_due_on_sunday(self):
        now = _at(2026, 12, 7, 1, 52)
        metric = {"as_of": "2026-12-04", "value": 0.64}
        self.assertFalse(is_due("cboe_pcr", metric, now, {}))

    def test_missing_metric_is_due(self):
        now = _at(2026, 12, 7, 1, 52)
        keys = due_keys({"payload": {"metrics": {}}}, now, {})
        self.assertEqual(keys[0], "cds")
        self.assertIn("wti", keys)
        self.assertIn("walcl", keys)
        self.assertEqual(keys, list(ORDER))


class EffrHistoryTests(unittest.TestCase):
    def test_change_points_keep_the_step_and_the_latest_print(self):
        daily = [
            {"date": "2024-12-02", "value": 4.58, "high": 4.75, "low": 4.50},
            {"date": "2024-12-03", "value": 4.58, "high": 4.75, "low": 4.50},
            {"date": "2024-12-19", "value": 4.33, "high": 4.50, "low": 4.25},
            {"date": "2024-12-20", "value": 4.33, "high": 4.50, "low": 4.25},
            {"date": "2026-12-03", "value": 3.89, "high": 4.00, "low": 3.75},
        ]
        steps = _effr_chart_history(daily)
        self.assertEqual([p["date"] for p in steps], ["2024-12-02", "2024-12-19", "2026-12-03"])
        self.assertEqual(steps[0]["value"], 4.58)
        self.assertEqual(steps[-1]["value"], 3.89)
        self.assertEqual(max(p["value"] for p in steps), max(p["value"] for p in daily))
        self.assertEqual(min(p["value"] for p in steps), min(p["value"] for p in daily))


class SofrSpreadTests(unittest.TestCase):
    def test_spread_uses_the_iorb_in_effect_that_day(self):
        sofr = [
            ("2025-12-10", 3.70),
            ("2025-12-11", 3.64),
            ("2026-12-01", 4.02),
            ("2026-12-02", 3.99),
            ("2026-12-03", 3.93),
        ]
        iorb = [
            ("2025-10-30", 3.90),
            ("2025-12-11", 3.65),
            ("2026-09-17", 3.90),
        ]
        hist = build_sofr_iorb_history(sofr, iorb)
        by_day = {p["date"]: p for p in hist}
        # Dec 10 is still the old IORB; the cut is effective Dec 11.
        self.assertEqual(by_day["2025-12-10"]["iorb"], 3.90)
        self.assertAlmostEqual(by_day["2025-12-10"]["value"], -20.0)
        self.assertEqual(by_day["2025-12-11"]["iorb"], 3.65)
        self.assertAlmostEqual(by_day["2025-12-11"]["value"], -1.0)
        self.assertAlmostEqual(by_day["2026-12-01"]["value"], 12.0)
        self.assertAlmostEqual(by_day["2026-12-02"]["value"], 9.0)
        self.assertAlmostEqual(by_day["2026-12-03"]["value"], 3.0)

    def test_sofr_not_due_on_sunday_when_thursday_is_in_hand(self):
        # 2026-12-07 03:02 UTC is Sunday 22:02 ET. Friday's SOFR prints Monday ~08:00.
        now = datetime(2026, 12, 7, 3, 2, tzinfo=UTC)
        self.assertFalse(is_due("sr3", {"as_of": "2026-12-03", "value": 3.0}, now, {}))

    def test_sofr_due_monday_after_the_0800_print(self):
        now = datetime(2026, 12, 7, 13, 10, tzinfo=UTC)  # 08:10 ET
        self.assertTrue(is_due("sr3", {"as_of": "2026-12-03", "value": 3.0}, now, {}))


class Us2yGapTests(unittest.TestCase):
    def test_sunday_night_expects_friday_close(self):
        # 2026-12-07 03:02 UTC is Sunday 22:02 ET. Friday's close should exist.
        now = datetime(2026, 12, 7, 3, 2, tzinfo=UTC)
        self.assertEqual(last_published_trading_day(now).isoformat(), "2026-12-04")

    def test_fill_appends_friday_and_keeps_the_treasury_close(self):
        points = [("2026-12-02", 4.86), ("2026-12-03", 4.86)]
        extra = [
            ("2026-12-03", 4.862),
            ("2026-12-04", 4.806),
            ("2026-12-05", 4.80),
            ("2026-12-07", 4.81),
        ]
        merged, filled = _fill_missing_closes(points, extra, "2026-12-04")
        self.assertEqual(filled, ["2026-12-04"])
        self.assertEqual(dict(merged)["2026-12-03"], 4.86)
        self.assertAlmostEqual(dict(merged)["2026-12-04"], 4.806)


if __name__ == "__main__":
    unittest.main()
