"""WTI / Brent monthly futures curve helpers. Network is mocked."""

from __future__ import annotations

import unittest
from datetime import date
from unittest import mock

import data_fetcher
from data_fetcher import (
    align_crude_contracts_to_headline,
    attach_crude_forward_curve,
    crude_contract_candidates,
    crude_last_trading_day,
    drop_inactive_crude_front,
    fetch_crude_forward_curve,
    fetch_crude_oil,
    prune_crude_curve_rows,
    summarize_crude_curve,
)


def _quote(symbol: str, month: str, price: float, as_of: str = "2026-12-18") -> dict:
    return {
        "symbol": symbol,
        "contract_month": month,
        "price": price,
        "as_of": as_of,
        "quote_ts": f"{as_of}T20:00:00Z",
        "host": "query1",
    }


class CandidateSymbolTests(unittest.TestCase):
    def test_wti_and_brent_month_codes_from_utc_date(self):
        today = date(2026, 12, 20)
        wti = crude_contract_candidates("CL", today=today, months=8)
        brent = crude_contract_candidates("BZ", today=today, months=8)
        self.assertEqual(
            [sym for _, sym in wti],
            [
                "CLZ26.NYM", "CLF27.NYM", "CLG27.NYM", "CLH27.NYM",
                "CLJ27.NYM", "CLK27.NYM", "CLM27.NYM", "CLN27.NYM",
            ],
        )
        self.assertEqual(
            [sym for _, sym in brent],
            [
                "BZZ26.NYM", "BZF27.NYM", "BZG27.NYM", "BZH27.NYM",
                "BZJ27.NYM", "BZK27.NYM", "BZM27.NYM", "BZN27.NYM",
            ],
        )
        self.assertEqual(wti[0][0], "2026-12")
        self.assertEqual(wti[1][0], "2027-01")

    def test_year_rollover_from_november(self):
        specs = crude_contract_candidates("CL", today=date(2026, 11, 2), months=4)
        self.assertEqual(
            [sym for _, sym in specs],
            ["CLX26.NYM", "CLZ26.NYM", "CLF27.NYM", "CLG27.NYM"],
        )


class CurveSummaryTests(unittest.TestCase):
    def test_backwardation_spread_is_m1_minus_m6(self):
        contracts = [
            {"contract_month": "2027-01", "price": 81.25, "symbol": "CLF27.NYM"},
            {"contract_month": "2027-02", "price": 80.69, "symbol": "CLG27.NYM"},
            {"contract_month": "2027-03", "price": 79.91, "symbol": "CLH27.NYM"},
            {"contract_month": "2027-04", "price": 78.94, "symbol": "CLJ27.NYM"},
            {"contract_month": "2027-05", "price": 77.86, "symbol": "CLK27.NYM"},
            {"contract_month": "2027-06", "price": 76.70, "symbol": "CLM27.NYM"},
        ]
        curve = summarize_crude_curve(contracts)
        self.assertEqual(curve["structure"], "backwardation")
        self.assertEqual(curve["m1_m6_spread"], 4.55)
        self.assertEqual(curve["contracts"][0]["spread_vs_m1"], 0.0)
        self.assertEqual(curve["contracts"][1]["spread_vs_m1"], -0.56)
        self.assertEqual(curve["contracts"][0]["tenor"], "M1")
        self.assertEqual(curve["contracts"][0]["label_en"], "Jan 27")
        self.assertEqual(curve["contracts"][5]["tenor"], "M6")

    def test_contango_when_deferred_month_is_richer(self):
        contracts = [
            {"contract_month": "2027-02", "price": 70.0},
            {"contract_month": "2027-03", "price": 71.5},
        ]
        curve = summarize_crude_curve(contracts)
        self.assertEqual(curve["structure"], "contango")
        self.assertEqual(curve["m1_m6_spread"], -1.5)


class FetchCurveTests(unittest.TestCase):
    def test_skips_expired_and_keeps_first_six_active(self):
        quotes = {
            "CLF27.NYM": _quote("CLF27.NYM", "2027-01", 81.25),
            "CLG27.NYM": _quote("CLG27.NYM", "2027-02", 80.69),
            "CLH27.NYM": _quote("CLH27.NYM", "2027-03", 79.91),
            "CLJ27.NYM": _quote("CLJ27.NYM", "2027-04", 78.94),
            "CLK27.NYM": _quote("CLK27.NYM", "2027-05", 77.86),
            "CLM27.NYM": _quote("CLM27.NYM", "2027-06", 76.70),
            "CLN27.NYM": _quote("CLN27.NYM", "2027-07", 75.51),
        }

        def fake_quote(symbol: str):
            row = quotes.get(symbol)
            return dict(row) if row else None

        with mock.patch.object(data_fetcher, "_yahoo_crude_contract_quote", side_effect=fake_quote):
            curve = fetch_crude_forward_curve("CL", today=date(2026, 12, 20))

        months = [c["contract_month"] for c in curve["contracts"]]
        self.assertEqual(months, ["2027-01", "2027-02", "2027-03", "2027-04", "2027-05", "2027-06"])
        self.assertEqual(len(curve["contracts"]), 6)
        self.assertEqual(curve["contracts"][0]["symbol"], "CLF27.NYM")
        self.assertTrue(all(c["price"] > 0 for c in curve["contracts"]))

    def test_brent_starts_one_month_later_when_jan_is_missing(self):
        quotes = {
            "BZG27.NYM": _quote("BZG27.NYM", "2027-02", 90.02),
            "BZH27.NYM": _quote("BZH27.NYM", "2027-03", 87.80),
            "BZJ27.NYM": _quote("BZJ27.NYM", "2027-04", 85.73),
            "BZK27.NYM": _quote("BZK27.NYM", "2027-05", 84.08),
            "BZM27.NYM": _quote("BZM27.NYM", "2027-06", 82.62),
            "BZN27.NYM": _quote("BZN27.NYM", "2027-07", 81.24),
        }

        def fake_quote(symbol: str):
            row = quotes.get(symbol)
            return dict(row) if row else None

        with mock.patch.object(data_fetcher, "_yahoo_crude_contract_quote", side_effect=fake_quote):
            curve = fetch_crude_forward_curve("BZ", today=date(2026, 12, 20))

        self.assertEqual(curve["contracts"][0]["symbol"], "BZG27.NYM")
        self.assertEqual(curve["contracts"][-1]["contract_month"], "2027-07")
        self.assertEqual(len(curve["contracts"]), 6)

    def test_stale_nearby_month_is_dropped(self):
        quotes = {
            "CLF27.NYM": _quote("CLF27.NYM", "2027-01", 81.25, as_of="2026-12-01"),
            "CLG27.NYM": _quote("CLG27.NYM", "2027-02", 80.69, as_of="2026-12-18"),
            "CLH27.NYM": _quote("CLH27.NYM", "2027-03", 79.91, as_of="2026-12-18"),
            "CLJ27.NYM": _quote("CLJ27.NYM", "2027-04", 78.94, as_of="2026-12-18"),
            "CLK27.NYM": _quote("CLK27.NYM", "2027-05", 77.86, as_of="2026-12-18"),
            "CLM27.NYM": _quote("CLM27.NYM", "2027-06", 76.70, as_of="2026-12-18"),
            "CLN27.NYM": _quote("CLN27.NYM", "2027-07", 75.51, as_of="2026-12-18"),
        }

        def fake_quote(symbol: str):
            row = quotes.get(symbol)
            return dict(row) if row else None

        with mock.patch.object(data_fetcher, "_yahoo_crude_contract_quote", side_effect=fake_quote):
            curve = fetch_crude_forward_curve("CL", today=date(2026, 12, 20))

        self.assertEqual(curve["contracts"][0]["symbol"], "CLG27.NYM")
        self.assertEqual(len(curve["contracts"]), 6)

    def test_wti_headline_roll_drops_january_even_if_it_still_quotes(self):
        quotes = {
            "CLF27.NYM": _quote("CLF27.NYM", "2027-01", 81.25),
            "CLG27.NYM": _quote("CLG27.NYM", "2027-02", 80.69),
            "CLH27.NYM": _quote("CLH27.NYM", "2027-03", 79.91),
            "CLJ27.NYM": _quote("CLJ27.NYM", "2027-04", 78.94),
            "CLK27.NYM": _quote("CLK27.NYM", "2027-05", 77.86),
            "CLM27.NYM": _quote("CLM27.NYM", "2027-06", 76.70),
            "CLN27.NYM": _quote("CLN27.NYM", "2027-07", 75.51),
        }

        def fake_quote(symbol: str):
            row = quotes.get(symbol)
            return dict(row) if row else None

        with mock.patch.object(data_fetcher, "_yahoo_crude_contract_quote", side_effect=fake_quote):
            curve = fetch_crude_forward_curve(
                "CL",
                today=date(2026, 12, 20),
                headline_price=80.69,
                headline_as_of="2026-12-18",
            )

        self.assertEqual(curve["contracts"][0]["symbol"], "CLG27.NYM")
        self.assertEqual(curve["contracts"][0]["price"], 80.69)
        self.assertEqual(
            [c["contract_month"] for c in curve["contracts"]],
            ["2027-02", "2027-03", "2027-04", "2027-05", "2027-06", "2027-07"],
        )
        self.assertEqual(curve["m1_m6_spread"], round(80.69 - 75.51, 2))

    def test_brent_headline_roll_drops_february_when_march_matches(self):
        quotes = {
            "BZG27.NYM": _quote("BZG27.NYM", "2027-02", 90.02),
            "BZH27.NYM": _quote("BZH27.NYM", "2027-03", 87.80),
            "BZJ27.NYM": _quote("BZJ27.NYM", "2027-04", 85.73),
            "BZK27.NYM": _quote("BZK27.NYM", "2027-05", 84.08),
            "BZM27.NYM": _quote("BZM27.NYM", "2027-06", 82.62),
            "BZN27.NYM": _quote("BZN27.NYM", "2027-07", 81.24),
            "BZQ27.NYM": _quote("BZQ27.NYM", "2027-08", 80.10),
        }

        def fake_quote(symbol: str):
            row = quotes.get(symbol)
            return dict(row) if row else None

        with mock.patch.object(data_fetcher, "_yahoo_crude_contract_quote", side_effect=fake_quote):
            curve = fetch_crude_forward_curve(
                "BZ",
                today=date(2026, 12, 21),
                headline_price=87.80,
                headline_as_of="2026-12-18",
            )

        self.assertEqual(curve["contracts"][0]["symbol"], "BZH27.NYM")
        self.assertEqual(curve["contracts"][0]["price"], 87.80)
        self.assertEqual(len(curve["contracts"]), 6)
        self.assertEqual(curve["contracts"][-1]["contract_month"], "2027-08")


class CurveRollHelpersTests(unittest.TestCase):
    def test_wti_january_2027_last_trade_is_before_christmas_week(self):
        # 25 Dec 2026 is a Friday holiday, so the pivot is 24 Dec and the
        # third prior business day is 21 Dec.
        self.assertEqual(crude_last_trading_day("CL", "2027-01"), date(2026, 12, 21))

    def test_brent_february_2027_expires_on_the_last_december_session(self):
        self.assertEqual(crude_last_trading_day("BZ", "2027-02"), date(2026, 12, 31))

    def test_inactive_friday_front_is_dropped_after_sunday_headline(self):
        rows = [
            {"symbol": "CLF27.NYM", "contract_month": "2027-01", "price": 81.25, "as_of": "2026-12-18"},
            {"symbol": "CLG27.NYM", "contract_month": "2027-02", "price": 81.06, "as_of": "2026-12-20"},
            {"symbol": "CLH27.NYM", "contract_month": "2027-03", "price": 80.26, "as_of": "2026-12-20"},
        ]
        kept = drop_inactive_crude_front(rows, "2026-12-20")
        self.assertEqual(kept[0]["symbol"], "CLG27.NYM")

    def test_align_picks_the_contract_matching_the_continuous_price(self):
        rows = [
            {"symbol": "CLF27.NYM", "contract_month": "2027-01", "price": 81.25, "quote_ts": "2026-12-18T21:50:16Z"},
            {"symbol": "CLG27.NYM", "contract_month": "2027-02", "price": 80.69, "quote_ts": "2026-12-18T21:59:53Z"},
            {"symbol": "CLH27.NYM", "contract_month": "2027-03", "price": 79.91, "quote_ts": "2026-12-18T21:59:41Z"},
        ]
        aligned = align_crude_contracts_to_headline(rows, 80.69, headline_ts="2026-12-18T21:59:53Z")
        self.assertEqual(aligned[0]["symbol"], "CLG27.NYM")

    def test_prune_expires_january_wti_after_last_trade(self):
        rows = [
            {"symbol": "CLF27.NYM", "contract_month": "2027-01", "price": 81.25, "as_of": "2026-12-21"},
            {"symbol": "CLG27.NYM", "contract_month": "2027-02", "price": 80.69, "as_of": "2026-12-22"},
            {"symbol": "CLH27.NYM", "contract_month": "2027-03", "price": 79.91, "as_of": "2026-12-22"},
            {"symbol": "CLJ27.NYM", "contract_month": "2027-04", "price": 78.94, "as_of": "2026-12-22"},
            {"symbol": "CLK27.NYM", "contract_month": "2027-05", "price": 77.86, "as_of": "2026-12-22"},
            {"symbol": "CLM27.NYM", "contract_month": "2027-06", "price": 76.70, "as_of": "2026-12-22"},
            {"symbol": "CLN27.NYM", "contract_month": "2027-07", "price": 75.51, "as_of": "2026-12-22"},
        ]
        kept = prune_crude_curve_rows(rows, "CL", today=date(2026, 12, 22), headline_price=80.69)
        self.assertEqual(kept[0]["symbol"], "CLG27.NYM")
        self.assertEqual(len(kept), 6)


class AttachResilienceTests(unittest.TestCase):
    def _prev_curve(self) -> dict:
        return summarize_crude_curve([
            {"contract_month": f"2027-0{i}", "price": 80.0 - i, "symbol": f"CL{i}", "as_of": "2026-12-17"}
            for i in range(1, 7)
        ])

    def test_partial_curve_keeps_previous_good_strip(self):
        metric = {"key": "wti", "value": 80.69}
        previous = {"forward_curve": self._prev_curve()}
        short = summarize_crude_curve([
            {"contract_month": "2027-02", "price": 80.69, "symbol": "CLG27.NYM"},
            {"contract_month": "2027-03", "price": 79.91, "symbol": "CLH27.NYM"},
        ])
        with mock.patch.object(data_fetcher, "fetch_crude_forward_curve", return_value=short):
            attach_crude_forward_curve(metric, "CL", previous)
        self.assertEqual(metric["forward_curve_fallback"], "previous")
        self.assertEqual(len(metric["forward_curve"]["contracts"]), 6)
        self.assertEqual(metric["value"], 80.69)

    def test_curve_exception_does_not_fail_headline_quote(self):
        metric = {"key": "brent", "value": 87.8, "status": "ok"}
        previous = {"forward_curve": self._prev_curve()}
        with mock.patch.object(data_fetcher, "fetch_crude_forward_curve", side_effect=RuntimeError("yahoo 503")):
            attach_crude_forward_curve(metric, "BZ", previous)
        self.assertEqual(metric["status"], "ok")
        self.assertEqual(metric["forward_curve_fallback"], "previous")
        self.assertEqual(metric["forward_curve"]["contracts"][0]["price"], 79.0)

    def test_fetch_crude_oil_survives_curve_failure(self):
        headline = {
            "key": "wti",
            "value": 80.69,
            "status": "ok",
            "history": [{"date": "2026-12-18", "value": 80.69}],
        }
        with mock.patch.object(data_fetcher, "fetch_yahoo_series", return_value=dict(headline)):
            with mock.patch.object(data_fetcher, "attach_crude_forward_curve", side_effect=RuntimeError("curve boom")):
                out = fetch_crude_oil(
                    "CL=F", "wti", "WTI 輕質原油", "WTI CRUDE OIL", "油", "#ff9e00", "CL",
                    {"forward_curve": self._prev_curve()},
                )
        self.assertEqual(out["value"], 80.69)
        self.assertEqual(out["forward_curve_fallback"], "previous")
        self.assertEqual(len(out["forward_curve"]["contracts"]), 6)


if __name__ == "__main__":
    unittest.main()
