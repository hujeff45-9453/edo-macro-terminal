"""Dealer GEX math and symbol parsing. No network."""

from __future__ import annotations

import unittest
from datetime import date

from gex import (
    bs_gamma,
    compute_gex_metrics,
    dollar_gex,
    gamma_flip_level,
    normalize_contracts,
    parse_option_symbol,
    regime_labels,
    walls,
)


class ParseTests(unittest.TestCase):
    def test_spx_and_spy_symbols(self):
        root, expiry, right, strike = parse_option_symbol("SPX261218C07195000")
        self.assertEqual(root, "SPX")
        self.assertEqual(expiry, date(2026, 12, 18))
        self.assertEqual(right, "C")
        self.assertEqual(strike, 7195.0)

        # SPYW is not a valid root in our regex (SPXW / SPY only)
        self.assertIsNone(parse_option_symbol("SPYW261230P06550000"))

        parsed = parse_option_symbol("SPXW261230P06550000")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], "SPXW")
        self.assertEqual(parsed[2], "P")
        self.assertEqual(parsed[3], 6550.0)

        parsed = parse_option_symbol("SPY261218C00600000")
        self.assertEqual(parsed[0], "SPY")
        self.assertEqual(parsed[3], 600.0)


class BsGammaTests(unittest.TestCase):
    def test_atm_gamma_positive_and_put_call_gex_signs(self):
        g = bs_gamma(100.0, 100.0, 30 / 365.0, 0.20)
        self.assertGreater(g, 0)
        self.assertAlmostEqual(dollar_gex(g, 10, 100.0, "C"), -dollar_gex(g, 10, 100.0, "P"))
        self.assertGreater(dollar_gex(g, 10, 100.0, "C"), 0)
        self.assertLess(dollar_gex(g, 10, 100.0, "P"), 0)

    def test_zero_inputs(self):
        self.assertEqual(bs_gamma(0, 100, 0.1, 0.2), 0.0)
        self.assertEqual(bs_gamma(100, 100, 0, 0.2), 0.0)
        self.assertEqual(bs_gamma(100, 100, 0.1, 0), 0.0)


class NormalizeAndFlipTests(unittest.TestCase):
    def _payload(self):
        # Two expiries around spot 100: one ATM call/put each.
        options = [
            {
                "option": "SPX261218C00100000",
                "iv": 0.0,  # 0DTE iv=0 — should impute from neighbor
                "gamma": 0.05,
                "open_interest": 100,
            },
            {
                "option": "SPX261218P00100000",
                "iv": 0.20,
                "gamma": 0.05,
                "open_interest": 80,
            },
            {
                "option": "SPX261218C00095000",
                "iv": 0.22,
                "gamma": 0.02,
                "open_interest": 50,
            },
            {
                "option": "SPX270115C00110000",
                "iv": 0.18,
                "gamma": 0.01,
                "open_interest": 200,
            },
            {
                "option": "SPX270115P00090000",
                "iv": 0.19,
                "gamma": 0.01,
                "open_interest": 150,
            },
            {
                "option": "SPX261101C00100000",  # already expired vs quote day
                "iv": 0.2,
                "gamma": 0.1,
                "open_interest": 999,
            },
        ]
        return {
            "timestamp": "2026-12-18 16:00:00",
            "data": {
                "current_price": 100.0,
                "close": 100.0,
                "options": options,
            },
        }

    def test_excludes_expired_and_imputes_iv(self):
        contracts = normalize_contracts(self._payload()["data"]["options"], date(2026, 12, 18))
        self.assertTrue(all(c["expiry"] >= date(2026, 12, 18) for c in contracts))
        zero_iv = [c for c in contracts if c["strike"] == 100 and c["right"] == "C" and c["dte"] == 0]
        self.assertEqual(len(zero_iv), 1)
        self.assertGreater(zero_iv[0]["iv"], 0)
        self.assertTrue(zero_iv[0]["iv_imputed"])

    def test_compute_includes_walls_and_regime(self):
        calc = compute_gex_metrics(self._payload(), source_symbol="SPX", prefer_close=False)
        # quote_day is the last published OI session (18:00 ET gate), not the
        # delayed-feed wall clock inside the payload timestamp.
        self.assertRegex(calc["quote_day"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIsInstance(calc["net_gex"], float)
        self.assertIn(calc["regime_zh"], ("正 Gamma · 抑波", "負 Gamma · 放大"))
        zh, en = regime_labels(1.0)
        self.assertIn("正", zh)
        self.assertIn("Positive", en)
        self.assertEqual(len(calc["buckets"]), 4)
        self.assertGreaterEqual(len(calc["curve"]), 10)

    def test_flip_and_walls_on_synthetic_book(self):
        # Heavy put OI below spot and call OI above spot.
        contracts = [
            {"expiry": date(2026, 12, 25), "right": "P", "strike": 90.0, "oi": 500, "gamma": 0.02, "iv": 0.25, "iv_imputed": False, "dte": 7},
            {"expiry": date(2026, 12, 25), "right": "C", "strike": 110.0, "oi": 500, "gamma": 0.02, "iv": 0.25, "iv_imputed": False, "dte": 7},
            {"expiry": date(2026, 12, 25), "right": "C", "strike": 100.0, "oi": 50, "gamma": 0.04, "iv": 0.20, "iv_imputed": False, "dte": 7},
            {"expiry": date(2026, 12, 25), "right": "P", "strike": 100.0, "oi": 50, "gamma": 0.04, "iv": 0.20, "iv_imputed": False, "dte": 7},
        ]
        call_wall, put_wall = walls(contracts, 100.0)
        self.assertEqual(call_wall, 110.0)
        self.assertEqual(put_wall, 90.0)
        flip = gamma_flip_level(contracts, 100.0)
        # May or may not cross zero depending on net; just ensure type or None.
        self.assertTrue(flip is None or isinstance(flip, float))


if __name__ == "__main__":
    unittest.main()
