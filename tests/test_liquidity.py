"""Liquidity composite math and publish windows. No network."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from unittest import mock

import liquidity
from liquidity import (
    attach_liquidity,
    band_of,
    build_composite,
    fred_points_to_billions,
    fred_series_points,
    money_label,
    parse_fred_graph_csv,
    parse_tga_rows,
    score_from_z,
)
from refresh_plan import _status_h41, _status_hy, _status_nfci, _status_tga, is_due, iso_utc

ET = ZoneInfo("America/New_York")


def _weekdays(n: int, start: date = date(2024, 1, 2)) -> list[str]:
    out: list[str] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _flat(days: list[str], value: float) -> list[tuple[str, float]]:
    return [(day, value) for day in days]


class ScoreMapTests(unittest.TestCase):
    def test_zero_z_is_neutral_and_half_sigma_is_the_band_edge(self):
        self.assertEqual(score_from_z(0), 50.0)
        self.assertEqual(score_from_z(0.5), 60.0)
        self.assertEqual(score_from_z(-0.5), 40.0)
        self.assertEqual(score_from_z(3), 100.0)
        self.assertEqual(score_from_z(-3), 0.0)
        self.assertEqual(band_of(60), "loose")
        self.assertEqual(band_of(40), "neutral")
        self.assertEqual(band_of(39.9), "tight")

    def test_money_label_uses_trillions_only_past_a_thousand_billion(self):
        self.assertEqual(money_label(6737.8), "$6.74T")
        self.assertEqual(money_label(885.7), "$886B")
        self.assertEqual(money_label(0.481), "$0.48B")


class CompositeTests(unittest.TestCase):
    def _series(self, days: list[str], **levels: float) -> dict[str, list[tuple[str, float]]]:
        return {key: _flat(days, value) for key, value in levels.items()}

    def test_flat_inputs_score_fifty_and_net_is_walcl_minus_tga_minus_rrp(self):
        days = _weekdays(80)
        series = self._series(
            days, walcl=7000, tga=800, rrp=100, reserves=3000, sr3=5, srf=0, hy_oas=3.5, nfci=-0.4,
        )
        built = build_composite(series, window=20)
        self.assertIsNotNone(built)
        assert built is not None
        self.assertEqual(built["net_value"], 6100.0)
        self.assertEqual(built["score"], 50.0)
        self.assertEqual(built["change_4w"], 0.0)
        self.assertEqual(built["omitted"], [])
        weights = [row["weight"] for row in built["contributions"]]
        self.assertAlmostEqual(sum(weights), 1.0)

    def test_wider_hy_oas_lowers_the_score(self):
        days = _weekdays(80)
        base = self._series(
            days, walcl=7000, tga=800, rrp=100, reserves=3000, sr3=5, srf=0, hy_oas=3.5, nfci=-0.4,
        )
        wider = self._series(
            days, walcl=7000, tga=800, rrp=100, reserves=3000, sr3=5, srf=0, hy_oas=3.5, nfci=-0.4,
        )
        wider["hy_oas"][-1] = (days[-1], 8.0)
        calm = build_composite(base, window=20)
        stressed = build_composite(wider, window=20)
        assert calm is not None and stressed is not None
        self.assertLess(stressed["score"], calm["score"])
        self.assertLess(stressed["score"], 40)

    def test_a_rising_net_liquidity_raises_the_score(self):
        days = _weekdays(80)
        series = self._series(
            days, walcl=6000, tga=800, rrp=100, reserves=3000, sr3=5, srf=0, hy_oas=3.5, nfci=-0.4,
        )
        for i in range(len(days) - 15, len(days)):
            series["walcl"][i] = (days[i], 6500)
        built = build_composite(series, window=20)
        assert built is not None
        self.assertGreater(built["change_4w"], 0)
        self.assertGreater(built["score"], 50)
        net_row = next(row for row in built["contributions"] if row["key"] == "net_liq")
        self.assertGreater(net_row["weighted_z"], 0)
        self.assertEqual(net_row["sign"], 1)

    def test_a_missing_input_is_dropped_and_weights_renormalize(self):
        days = _weekdays(80)
        series = self._series(
            days, walcl=7000, tga=800, rrp=100, reserves=3000, sr3=5, srf=0, hy_oas=3.5,
        )
        built = build_composite(series, window=20)
        assert built is not None
        self.assertEqual(built["score"], 50.0)
        self.assertIn("nfci", built["omitted"])
        used = [row["weight_used"] for row in built["contributions"] if not row["omitted"]]
        self.assertAlmostEqual(sum(used), 1.0, places=3)

    def test_stale_tga_propagates_warning_to_net_liq_and_liq_score(self):
        days = _weekdays(540)

        def _metric(key: str, val: float, stale: bool = False):
            return {
                "key": key,
                "value": val,
                "as_of": days[-1] if not stale else days[-5],
                "stale": stale,
                "history": [{"date": d, "value": val} for d in (days if not stale else days[:-4])],
            }

        metrics = {
            "walcl": _metric("walcl", 7000.0),
            "tga": _metric("tga", 800.0, stale=True),
            "rrp": _metric("rrp", 100.0),
            "reserves": _metric("reserves", 3000.0),
            "sr3": _metric("sr3", 5.0),
            "srf": _metric("srf", 0.0),
            "hy_oas": _metric("hy_oas", 3.5),
            "nfci": _metric("nfci", -0.4),
        }
        attach_liquidity(metrics)
        self.assertTrue(metrics["net_liq"]["stale"])
        self.assertEqual(metrics["net_liq"]["stale_components"], ["tga"])
        self.assertIn("TGA", metrics["net_liq"]["sub_label"])
        self.assertIn("TGA", metrics["net_liq"]["sub_label_en"])
        self.assertTrue(metrics["liq_score"]["stale"])
        self.assertIn("tga", metrics["liq_score"]["stale_components"])


class ParserTests(unittest.TestCase):
    def test_tga_closing_balance_uses_open_today_when_close_is_null(self):
        rows = [
            {
                "record_date": "2026-12-07",
                "account_type": "Treasury General Account (TGA) Closing Balance",
                "close_today_bal": "null",
                "open_today_bal": "885747",
            },
            {
                "record_date": "2026-12-07",
                "account_type": "Treasury General Account (TGA) Opening Balance",
                "close_today_bal": "null",
                "open_today_bal": "871712",
            },
        ]
        self.assertEqual(parse_tga_rows(rows), [("2026-12-07", 885.747)])

    def test_fred_millions_become_billions_and_a_small_walcl_is_rejected(self):
        scaled = fred_points_to_billions("WALCL", [("2026-12-02", 6737773)])
        self.assertAlmostEqual(scaled[0][1], 6737.773)
        with self.assertRaises(ValueError):
            fred_points_to_billions("WALCL", [("2026-12-02", 6700)])
        rrp = fred_points_to_billions("RRPONTSYD", [("2026-12-08", 0.481)])
        self.assertEqual(rrp[0][1], 0.481)

    def test_alfred_vintage_header_is_accepted(self):
        text = "observation_date,NFCI_20261219\n2026-12-04,-0.441\n2026-12-11,-0.433\n"
        points = parse_fred_graph_csv(text, "NFCI")
        self.assertEqual(points[-1], ("2026-12-11", -0.433))

    def test_html_access_denied_is_rejected(self):
        html = "<HTML><HEAD>\n<TITLE>Access Denied</TITLE>\n</HEAD><BODY>no</BODY></HTML>"
        with self.assertRaises(ValueError):
            parse_fred_graph_csv(html, "WALCL")


class FredFallbackTests(unittest.TestCase):
    def test_fred_403_falls_back_to_alfred_csv(self):
        alfred = "observation_date,RPONTSYD_20261218\n2026-12-17,0.0\n2026-12-18,0.001\n"

        def fake_get(url, timeout=40, attempts=4):
            if "://fred.stlouisfed.org/" in url:
                raise liquidity.urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
            if "://alfred.stlouisfed.org/" in url:
                return alfred.encode("utf-8")
            raise AssertionError(url)

        with mock.patch.object(liquidity, "_http_get", side_effect=fake_get):
            points, origin = fred_series_points("RPONTSYD", "2026-12-01")
        self.assertEqual(origin, "alfred")
        self.assertEqual(points[-1], ("2026-12-18", 0.001))

    def test_fetch_nfci_labels_alfred_fallback(self):
        from datetime import date, timedelta

        day = date(2024, 1, 5)
        points = []
        while day <= date(2026, 12, 11):
            points.append((day.isoformat(), -0.433))
            day += timedelta(days=7)

        with mock.patch.object(liquidity, "fred_series_points", return_value=(points, "alfred")):
            metric = liquidity.fetch_nfci()
        self.assertEqual(metric["fallback"], "alfred")
        self.assertIn("ALFRED NFCI", metric["source"])
        self.assertEqual(metric["as_of"], "2026-12-11")
        self.assertEqual(metric["value"], -0.433)
        self.assertNotIn("fetch_error", metric)
        self.assertNotEqual(metric.get("status"), "error")
        self.assertNotEqual(metric.get("status"), "stale")


class PublishWindowTests(unittest.TestCase):
    def test_h41_is_current_on_tuesday_and_due_thursday_afternoon(self):
        metric = {"as_of": "2026-12-02"}
        tuesday = datetime(2026, 12, 8, 18, 0, tzinfo=ET)
        behind, window = _status_h41(metric, tuesday)
        self.assertFalse(behind)
        self.assertFalse(window)
        thursday_pm = datetime(2026, 12, 10, 17, 0, tzinfo=ET)
        behind, window = _status_h41(metric, thursday_pm)
        self.assertTrue(behind)
        self.assertTrue(window)
        thursday_am = datetime(2026, 12, 10, 12, 0, tzinfo=ET)
        behind, window = _status_h41(metric, thursday_am)
        self.assertFalse(behind)
        self.assertFalse(window)

    def test_nfci_friday_is_current_until_the_next_wednesday_release(self):
        metric = {"as_of": "2026-11-27"}
        tuesday = datetime(2026, 12, 8, 18, 0, tzinfo=ET)
        behind, _window = _status_nfci(metric, tuesday)
        self.assertFalse(behind)
        wednesday = datetime(2026, 12, 9, 11, 0, tzinfo=ET)
        behind, window = _status_nfci(metric, wednesday)
        self.assertTrue(behind)
        self.assertTrue(window)

    def test_tga_tuesday_evening_still_accepts_monday_and_polls_for_today(self):
        # DTS for Monday is published Tuesday by 16:00 ET. After that print,
        # Monday's close is current and Tuesday's statement is not due yet.
        metric = {"as_of": "2026-12-07"}
        tuesday = datetime(2026, 12, 8, 18, 0, tzinfo=ET)
        behind, window = _status_tga(metric, tuesday)
        self.assertFalse(behind)
        self.assertFalse(window)
        wednesday = datetime(2026, 12, 9, 10, 0, tzinfo=ET)
        behind, window = _status_tga(metric, wednesday)
        self.assertFalse(behind)
        self.assertFalse(window)

    def test_tga_monday_morning_keeps_thursday_close_until_friday_dts_posts(self):
        # Friday's DTS is published Monday by 16:00 ET. Before that, Thursday
        # is the latest guaranteed TGA and must not raise 資料滯後.
        metric = {"as_of": "2026-12-17"}
        monday_morning = datetime(2026, 12, 21, 11, 30, tzinfo=ET)
        behind, window = _status_tga(metric, monday_morning)
        self.assertFalse(behind)
        self.assertFalse(window)
        monday_after_grace = datetime(2026, 12, 21, 16, 45, tzinfo=ET)
        behind, window = _status_tga(metric, monday_after_grace)
        self.assertTrue(behind)
        self.assertTrue(window)
        friday_posted = {"as_of": "2026-12-18"}
        behind, window = _status_tga(friday_posted, monday_after_grace)
        self.assertFalse(behind)
        self.assertFalse(window)

    def test_tga_weekend_does_not_expect_fridays_unpublished_statement(self):
        metric = {"as_of": "2026-12-17"}
        saturday = datetime(2026, 12, 19, 12, 0, tzinfo=ET)
        behind, window = _status_tga(metric, saturday)
        self.assertFalse(behind)
        self.assertFalse(window)

    def test_a_failed_fetch_stays_due_right_after_the_attempt(self):
        now = datetime(2026, 12, 9, 0, 10, tzinfo=ET)
        metric = {"status": "error", "error": "HTTP Error 404: Not Found", "as_of": ""}
        state = {"walcl": iso_utc(now - timedelta(minutes=5))}
        self.assertTrue(is_due("walcl", metric, now, state))

    def test_hy_oas_is_not_required_same_day(self):
        metric = {"as_of": "2026-12-07"}
        tuesday = datetime(2026, 12, 8, 14, 0, tzinfo=ET)
        behind, window = _status_hy(metric, tuesday)
        self.assertFalse(behind)
        self.assertFalse(window)


if __name__ == "__main__":
    unittest.main()
