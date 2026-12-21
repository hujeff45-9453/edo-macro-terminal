"""Clock and publish-window tests. No network."""

from __future__ import annotations

import io
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

import build_static
import data_fetcher
from data_fetcher import (
    _derived,
    _effr_chart_history,
    _fill_missing_closes,
    _http_get,
    _prefer_extended_quote,
    build_sofr_iorb_history,
    fetch_bofa_bull_bear,
    fetch_metrics,
    implied_fomc_path,
)
from refresh_plan import (
    CATCHUP_GAP,
    LIVE_SNAPSHOT_GAP,
    ORDER,
    SPECS,
    annotate,
    due_keys,
    is_due,
    iso_utc,
    lag,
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

    def test_us10y_catchup_when_the_quote_is_from_before_the_close(self):
        # Wednesday 2026-12-09 07:30 ET. Cash is closed. The stored tick is
        # Tuesday 08:22 ET, so the close was never captured.
        now = _at(2026, 12, 9, 12, 30)
        metric = {
            "key": "us10y",
            "as_of": "2026-12-08",
            "value": 5.01,
            "quote_ts": "2026-12-08T13:22:15Z",
            "fetched_at": "2026-12-08T13:37:00Z",
        }
        self.assertTrue(is_due("us10y", metric, now, {}))

    def test_us10y_not_due_after_a_post_close_fetch(self):
        now = _at(2026, 12, 9, 12, 30)
        metric = {
            "key": "us10y",
            "as_of": "2026-12-08",
            "value": 5.004,
            "quote_ts": "2026-12-08T19:59:55Z",
            "fetched_at": "2026-12-09T12:40:00Z",
        }
        self.assertFalse(is_due("us10y", metric, now, {}))

    def test_vix_and_us10y_closed_sunday_evening(self):
        self.assertNotIn("uso", ORDER)
        self.assertNotIn("uso", SPECS)
        now = _at(2026, 12, 7, 1, 52)
        for key in ("vix", "vix3m", "us10y"):
            self.assertFalse(
                is_due(key, {"key": key, "as_of": "2026-12-04", "value": 1}, now, {}),
                key,
            )

    def test_live_snapshot_gap_fits_thirty_minute_grid(self):
        self.assertLessEqual(LIVE_SNAPSHOT_GAP, timedelta(minutes=30))
        now = _at(2026, 12, 7, 1, 52)
        metric = {
            "key": "wti",
            "as_of": "2026-12-06",
            "value": 84.07,
            "fetched_at": iso_utc(now - timedelta(minutes=30)),
        }
        self.assertTrue(is_due("wti", metric, now, {}))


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


class FomcPathTests(unittest.TestCase):
    def _curve(self):
        # Live strip on the morning of the December 2026 decision.
        return [
            {"symbol": "ZQZ26.CBT", "contract_month": "2026-12", "implied_rate": 4.07},
            {"symbol": "ZQF27.CBT", "contract_month": "2027-01", "implied_rate": 4.165},
            {"symbol": "ZQH27.CBT", "contract_month": "2027-03", "implied_rate": 4.395},
        ]

    def test_meeting_day_includes_december_and_chains_january(self):
        path, omitted = implied_fomc_path(self._curve(), 3.89, "2026-12-09")
        self.assertEqual(omitted, [])
        self.assertEqual([row["meeting_date"] for row in path], ["2026-12-09", "2027-01-27"])
        self.assertEqual(path[0]["contract"], "ZQZ26.CBT")
        self.assertAlmostEqual(path[0]["implied_rate"], 4.1436, places=3)
        self.assertLess(abs(path[0]["implied_rate"] - path[0]["rate_before"]), 1.0)
        self.assertAlmostEqual(path[1]["rate_before"], path[0]["implied_rate"], places=4)
        self.assertLess(path[1]["implied_rate"], 5.0)
        self.assertGreater(path[1]["implied_rate"], 3.5)

    def test_day_before_still_starts_at_december_when_october_is_not_quoted(self):
        path, omitted = implied_fomc_path(self._curve(), 3.89, "2026-12-08")
        self.assertEqual(omitted, [])
        self.assertEqual(path[0]["meeting_date"], "2026-12-09")

    def test_missing_december_contract_does_not_publish_the_january_spike(self):
        curve = [
            {"symbol": "ZQF27.CBT", "contract_month": "2027-01", "implied_rate": 4.165},
            {"symbol": "ZQH27.CBT", "contract_month": "2027-03", "implied_rate": 4.395},
        ]
        path, _omitted = implied_fomc_path(curve, 3.89, "2026-12-09")
        self.assertEqual(path, [])

    def test_move_beyond_100bp_is_omitted_and_not_chained(self):
        curve = [
            {"symbol": "ZQF27.CBT", "contract_month": "2027-01", "implied_rate": 4.165},
            {"symbol": "ZQH27.CBT", "contract_month": "2027-03", "implied_rate": 4.395},
        ]
        path, omitted = implied_fomc_path(curve, 3.89, "2027-01-27")
        self.assertEqual(path, [])
        self.assertEqual(omitted[0]["meeting_date"], "2027-01-27")
        self.assertTrue(omitted[0]["omitted"])
        self.assertGreater(abs(omitted[0]["move_bp"]), 100)


class ExtendedQuoteTests(unittest.TestCase):
    def test_premarket_bar_replaces_the_regular_close(self):
        ts, price = _prefer_extended_quote(1796763600, 137.17, (1796819886, 137.48))
        self.assertEqual(ts, 1796819886)
        self.assertEqual(price, 137.48)

    def test_older_intraday_bar_is_ignored(self):
        ts, price = _prefer_extended_quote(1796819886, 137.48, (1796763600, 137.17))
        self.assertEqual(ts, 1796819886)
        self.assertEqual(price, 137.48)


class LagAndAnnotateTests(unittest.TestCase):
    def test_lag_official_series_behind_vs_current(self):
        # Monday 2026-12-07 10:10 ET (15:10 UTC): Friday EFFR (2026-12-04) expected.
        now = _at(2026, 12, 7, 15, 10)
        behind, expected = lag("fed", {"as_of": "2026-12-03", "value": 3.89}, now)
        self.assertTrue(behind)
        self.assertEqual(expected, "2026-12-04")

        behind_ok, expected_ok = lag("fed", {"as_of": "2026-12-04", "value": 3.89}, now)
        self.assertFalse(behind_ok)
        self.assertEqual(expected_ok, "2026-12-04")

    def test_lag_tga_monday_morning_accepts_thursday_dts(self):
        # Monday 2026-12-21 11:30 ET == 16:30 UTC. Friday's DTS is not due
        # until 16:00 ET, so Thursday's TGA is current.
        now = _at(2026, 12, 21, 16, 30)
        current, expected = lag("tga", {"as_of": "2026-12-17", "value": 902.9, "status": "ok"}, now)
        self.assertFalse(current)
        self.assertEqual(expected, "2026-12-17")

        late, expected_late = lag(
            "tga",
            {"as_of": "2026-12-17", "value": 902.9, "status": "ok"},
            _at(2026, 12, 21, 21, 45),  # 16:45 ET, after the 16:30 grace
        )
        self.assertTrue(late)
        self.assertEqual(expected_late, "2026-12-18")

    def test_lag_fetch_error_marks_official_series_stale_until_cleared(self):
        now = _at(2026, 12, 21, 16, 30)
        healthy = {"as_of": "2026-12-11", "value": -0.433, "status": "ok"}
        self.assertFalse(lag("nfci", healthy, now)[0])
        failed = {**healthy, "fetch_error": {"at": "2026-12-21T16:00:00Z", "msg": "FRED 403"}}
        self.assertTrue(lag("nfci", failed, now)[0])

    def test_lag_bofa_older_than_8_days_is_stale(self):
        now = _at(2026, 12, 11, 15, 0)
        stale_old, expected = lag("bofa_bb", {"as_of": "2026-11-20", "value": 7.1}, now)
        self.assertTrue(stale_old)
        self.assertIsNotNone(expected)

        stale_fresh, _ = lag("bofa_bb", {"as_of": "2026-12-05", "value": 6.1}, now)
        self.assertFalse(stale_fresh)

        stale_flagged, _ = lag("bofa_bb", {"as_of": "2026-12-11", "value": 6.1, "status": "stale"}, now)
        self.assertTrue(stale_flagged)

    def test_lag_live_open_session_90_minute_threshold(self):
        # Sunday 2026-12-06 20:52 ET == 2026-12-07 01:52 UTC (Globex open).
        now = _at(2026, 12, 7, 1, 52)
        fresh = {
            "key": "wti",
            "as_of": "2026-12-06",
            "value": 84.1,
            "quote_ts": iso_utc(now - timedelta(minutes=45)),
        }
        self.assertEqual(lag("wti", fresh, now)[0], False)

        stale = {
            "key": "wti",
            "as_of": "2026-12-06",
            "value": 84.1,
            "quote_ts": iso_utc(now - timedelta(minutes=95)),
        }
        self.assertEqual(lag("wti", stale, now)[0], True)

        missing_ts = {"key": "wti", "as_of": "2026-12-06", "value": 84.1}
        self.assertEqual(lag("wti", missing_ts, now)[0], True)

    def test_sunday_globex_open_keeps_friday_close_during_grace(self):
        # Sunday 2026-12-20 18:00:32 ET == 23:00:32 UTC. Yahoo still showed
        # Friday's 16:59 ET print, which is older than 90 minutes.
        now = _at(2026, 12, 20, 23, 0)
        friday_close = {
            "key": "wti",
            "as_of": "2026-12-18",
            "value": 80.69,
            "quote_ts": "2026-12-18T21:59:53Z",
        }
        self.assertEqual(lag("wti", friday_close, now)[0], False)
        self.assertEqual(lag("brent", {**friday_close, "key": "brent", "value": 87.80}, now)[0], False)
        self.assertEqual(lag("zq", {**friday_close, "key": "zq", "value": 4.067}, now)[0], False)

        annotate(friday_close, now, fetched=True)
        self.assertFalse(friday_close["stale"])
        self.assertEqual(friday_close["freshness"], "live")

    def test_sunday_globex_after_grace_friday_close_is_stale(self):
        # 20:30 ET is 150 minutes after the 18:00 reopen.
        now = _at(2026, 12, 21, 1, 30)
        friday_close = {
            "key": "wti",
            "as_of": "2026-12-18",
            "value": 80.69,
            "quote_ts": "2026-12-18T21:59:53Z",
        }
        self.assertEqual(lag("wti", friday_close, now)[0], True)

    def test_sunday_grace_does_not_cover_a_missed_thursday_print(self):
        now = _at(2026, 12, 20, 23, 0)
        old = {
            "key": "wti",
            "as_of": "2026-12-17",
            "value": 79.10,
            "quote_ts": "2026-12-17T21:59:53Z",
        }
        self.assertEqual(lag("wti", old, now)[0], True)

    def test_lag_live_closed_session_checks_last_session_date(self):
        # Saturday 2026-12-05 18:00 UTC: last session close was Friday 2026-12-04.
        now = _at(2026, 12, 5, 18, 0)
        current, expected = lag("wti", {"key": "wti", "as_of": "2026-12-04", "value": 83.15}, now)
        self.assertFalse(current)
        self.assertEqual(expected, "2026-12-04")

        behind, expected_b = lag("wti", {"key": "wti", "as_of": "2026-12-03", "value": 82.0}, now)
        self.assertTrue(behind)
        self.assertEqual(expected_b, "2026-12-04")

    def test_annotate_writes_stale_expected_and_never_demotes_open_live_quote(self):
        # Globex open, quote_ts is 40 minutes old (>20m old build threshold, <90m stale).
        now = _at(2026, 12, 7, 1, 52)
        m = {
            "key": "wti",
            "as_of": "2026-12-06",
            "value": 84.1,
            "quote_ts": iso_utc(now - timedelta(minutes=40)),
        }
        annotate(m, now, fetched=True)
        self.assertEqual(m["freshness"], "live")
        self.assertFalse(m["stale"])
        self.assertEqual(m["expected_as_of"], "2026-12-06")
        self.assertEqual(m["last_ok_at"], iso_utc(now))

        # Even when quote_ts is 100 minutes old, freshness stays "live" while stale=True.
        m_old = {
            "key": "wti",
            "as_of": "2026-12-06",
            "value": 84.1,
            "quote_ts": iso_utc(now - timedelta(minutes=100)),
        }
        annotate(m_old, now, fetched=False)
        self.assertEqual(m_old["freshness"], "live")
        self.assertTrue(m_old["stale"])


class FetchResilienceTests(unittest.TestCase):
    def test_keep_old_value_on_failure_and_persist_errors_until_recovery(self):
        prev_metric = {
            "key": "wti",
            "name": "WTI 原油",
            "value": 83.15,
            "display": "$83.15",
            "as_of": "2026-12-04",
            "status": "ok",
            "last_ok_at": "2026-12-04T21:00:00Z",
        }
        previous = {
            "metrics": {
                "wti": dict(prev_metric),
                "uso": {"key": "uso", "value": 138.0, "as_of": "2026-12-04"},
            },
            "errors": {"vix": "previous vix error"},
        }

        def failing_wti():
            raise RuntimeError("upstream 503")

        with mock.patch.object(data_fetcher, "_tasks", return_value={"wti": failing_wti}):
            out = fetch_metrics(only=["wti"], previous=previous, timeout=5.0, retry_delay=0.0)

        # USO dropped because it is not in ORDER.
        self.assertNotIn("uso", out["metrics"])
        # Last good value preserved with fetch_error and last_ok_at.
        m = out["metrics"]["wti"]
        self.assertEqual(m["value"], 83.15)
        self.assertEqual(m["as_of"], "2026-12-04")
        self.assertEqual(m["last_ok_at"], "2026-12-04T21:00:00Z")
        self.assertIn("fetch_error", m)
        self.assertIn("upstream 503", m["fetch_error"]["msg"])
        self.assertIn("at", m["fetch_error"])
        # Errors persisted across runs.
        self.assertIn("wti", out["errors"])
        self.assertIn("vix", out["errors"])

        # Subsequent due run touching only another key keeps wti error.
        with mock.patch.object(
            data_fetcher,
            "_tasks",
            return_value={"brent": lambda: {"key": "brent", "value": 91.0, "as_of": "2026-12-04", "status": "ok"}},
        ):
            out2 = fetch_metrics(only=["brent"], previous=out, timeout=5.0, retry_delay=0.0)
        self.assertIn("wti", out2["errors"])
        self.assertIn("fetch_error", out2["metrics"]["wti"])

        # Recovery clears fetch_error and payload.errors["wti"].
        with mock.patch.object(
            data_fetcher,
            "_tasks",
            return_value={"wti": lambda: {"key": "wti", "value": 85.0, "as_of": "2026-12-07", "status": "ok"}},
        ):
            out3 = fetch_metrics(only=["wti"], previous=out2, timeout=5.0, retry_delay=0.0)
        self.assertNotIn("wti", out3["errors"])
        self.assertNotIn("fetch_error", out3["metrics"]["wti"])
        self.assertEqual(out3["metrics"]["wti"]["value"], 85.0)

    def test_alfred_fallback_success_clears_fetch_error_errors_and_stale(self):
        previous = {
            "metrics": {
                "nfci": {
                    "key": "nfci",
                    "value": -0.429,
                    "as_of": "2026-12-04",
                    "status": "ok",
                    "stale": True,
                    "fetch_error": {"at": "2026-12-20T12:00:00Z", "msg": "FRED 403"},
                    "last_ok_at": "2026-12-19T12:00:00Z",
                    "history": [{"date": "2026-12-04", "value": -0.429}],
                }
            },
            "errors": {"nfci": "FRED 403"},
        }

        def alfred_nfci():
            return {
                "key": "nfci",
                "value": -0.433,
                "as_of": "2026-12-11",
                "status": "ok",
                "source": "ALFRED NFCI (Chicago Fed National Financial Conditions Index, FRED CSV fallback)",
                "fallback": "alfred",
                "history": [
                    {"date": "2026-12-04", "value": -0.429},
                    {"date": "2026-12-11", "value": -0.433},
                ],
            }

        with mock.patch.object(data_fetcher, "_tasks", return_value={"nfci": alfred_nfci}):
            out = fetch_metrics(only=["nfci"], previous=previous, timeout=5.0, retry_delay=0.0)

        metric = out["metrics"]["nfci"]
        self.assertEqual(metric["value"], -0.433)
        self.assertEqual(metric["as_of"], "2026-12-11")
        self.assertEqual(metric["fallback"], "alfred")
        self.assertNotIn("fetch_error", metric)
        self.assertNotIn("nfci", out["errors"])
        annotate(metric, _at(2026, 12, 21, 16, 30), fetched=True)
        self.assertFalse(metric["stale"])
        self.assertFalse(lag("nfci", metric, _at(2026, 12, 21, 16, 30))[0])

    def test_fetch_metrics_whole_task_retry_recovers_transient_failure(self):
        attempts = {"n": 0}

        def flaky():
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient blip")
            return {"key": "wti", "value": 84.5, "as_of": "2026-12-07", "status": "ok"}

        with mock.patch.object(data_fetcher, "_tasks", return_value={"wti": flaky}):
            out = fetch_metrics(only=["wti"], previous={"metrics": {}}, timeout=5.0, retry_delay=0.0)

        self.assertEqual(attempts["n"], 2)
        self.assertEqual(out["metrics"]["wti"]["value"], 84.5)
        self.assertNotIn("wti", out["errors"])

    def test_fetch_metrics_deadline_keeps_old_value_for_slow_task(self):
        def slow_task():
            time.sleep(0.5)
            return {"key": "wti", "value": 99.0, "as_of": "2026-12-07", "status": "ok"}

        previous = {
            "metrics": {
                "wti": {"key": "wti", "value": 83.0, "as_of": "2026-12-04", "last_ok_at": "2026-12-04T20:00:00Z"},
            }
        }
        with mock.patch.object(data_fetcher, "_tasks", return_value={"wti": slow_task}):
            out = fetch_metrics(only=["wti"], previous=previous, timeout=0.05, retry_delay=0.0)

        self.assertEqual(out["metrics"]["wti"]["value"], 83.0)
        self.assertIn("fetch_error", out["metrics"]["wti"])
        self.assertIn("timed out", out["metrics"]["wti"]["fetch_error"]["msg"])
        self.assertIn("wti", out["errors"])

    def test_http_get_retries_on_429_and_honors_retry_after(self):
        class _Resp:
            def __init__(self, data: bytes):
                self._data = data

            def read(self):
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = {"n": 0}
        sleeps: list[float] = []

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {"Retry-After": "2"}, io.BytesIO(b"")
                )
            return _Resp(b"ok-body")

        with mock.patch.object(data_fetcher.urllib.request, "urlopen", side_effect=fake_urlopen), mock.patch.object(
            data_fetcher.time, "sleep", side_effect=sleeps.append
        ):
            body = _http_get("https://example.com/test", retries=3)

        self.assertEqual(body, b"ok-body")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 2.0)

    def test_vix_ratio_requires_matching_dates(self):
        matched = _derived(
            {
                "vix": {"value": 20.0, "as_of": "2026-12-11"},
                "vix3m": {"value": 22.0, "as_of": "2026-12-11"},
            }
        )
        self.assertAlmostEqual(matched["vix_ratio"], 20.0 / 22.0, places=3)
        self.assertFalse(matched["vix_ratio_mixed_date"])

        mixed = _derived(
            {
                "vix": {"value": 20.0, "as_of": "2026-12-11"},
                "vix3m": {"value": 22.0, "as_of": "2026-12-10"},
            }
        )
        self.assertIsNone(mixed["vix_ratio"])
        self.assertTrue(mixed["vix_ratio_mixed_date"])
        self.assertEqual(mixed["vix_alert"], "mixed")
        self.assertEqual(mixed["vix_ratio_dates"], {"vix": "2026-12-11", "vix3m": "2026-12-10"})

    def test_bofa_raises_when_all_sources_fail_and_flags_stale_when_old(self):
        with mock.patch.object(
            data_fetcher, "_bofa_google_news_readings", side_effect=RuntimeError("gnews down")
        ), mock.patch.object(
            data_fetcher, "_bofa_bing_news_readings", side_effect=RuntimeError("bing down")
        ):
            with self.assertRaises(RuntimeError):
                fetch_bofa_bull_bear()

        # When Bing succeeds with an old reading (>8 days), status must be "stale" and fallback labeled.
        with mock.patch.object(
            data_fetcher, "_bofa_google_news_readings", side_effect=RuntimeError("gnews empty")
        ), mock.patch.object(
            data_fetcher, "_bofa_bing_news_readings", return_value={"2026-11-20": 7.1}
        ):
            res = fetch_bofa_bull_bear()
        self.assertEqual(res["status"], "stale")
        self.assertEqual(res["fallback"], "bing_news")
        self.assertIn("Bing News fallback", res["source"])

    def test_build_static_rebase_preserves_last_full_refresh_and_prunes_removed_keys(self):
        remote = {
            "metrics": {
                "wti": {"key": "wti", "value": 84.0, "as_of": "2026-12-11", "fetched_at": "2026-12-11T14:55:00Z"},
                "uso": {"key": "uso", "value": 138.0, "as_of": "2026-12-11"},
            },
            "errors": {"tga": "timeout"},
            "last_full_refresh": {"id": "premarket-20261211", "at": "2026-12-11T13:32:00Z"},
        }
        local = {
            "metrics": {
                "wti": {"key": "wti", "value": 83.5, "as_of": "2026-12-11", "fetched_at": "2026-12-11T14:30:00Z"},
                "brent": {"key": "brent", "value": 92.0, "as_of": "2026-12-11", "fetched_at": "2026-12-11T15:00:00Z"},
            },
            "errors": {},
            "last_full_refresh": {"id": "premarket-20261210", "at": "2026-12-10T13:32:00Z"},
        }
        merged = build_static._rebase(local, remote, "due", {"brent"}, ["brent"], "", {"brent"})
        self.assertNotIn("uso", merged["metrics"])
        self.assertEqual(merged["metrics"]["wti"]["value"], 84.0)
        self.assertEqual(merged["metrics"]["brent"]["value"], 92.0)
        self.assertEqual(merged["last_full_refresh"]["id"], "premarket-20261211")
        self.assertEqual(merged["errors"]["tga"], "timeout")


if __name__ == "__main__":
    unittest.main()
