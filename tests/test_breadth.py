"""S&P 500 breadth helpers. No network."""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from breadth import (
    build_breadth_series,
    divergence_active,
    parse_sp500_tickers_from_html,
    pct_above_ma,
    status_band,
    yahoo_symbol,
)


class SymbolTests(unittest.TestCase):
    def test_yahoo_symbol_dot_to_dash(self):
        self.assertEqual(yahoo_symbol("BRK.B"), "BRK-B")
        self.assertEqual(yahoo_symbol("BF.B"), "BF-B")
        self.assertEqual(yahoo_symbol("aapl"), "AAPL")


class BandTests(unittest.TestCase):
    def test_status_bands(self):
        self.assertEqual(status_band(10)[0], "oversold")
        self.assertEqual(status_band(35)[0], "weak")
        self.assertEqual(status_band(55)[0], "healthy")
        self.assertEqual(status_band(75)[0], "strong")
        self.assertEqual(status_band(85)[0], "overheated")
        self.assertEqual(status_band(80)[0], "strong")

    def test_divergence(self):
        self.assertTrue(divergence_active(97.5, 100.0, 35.0))
        self.assertFalse(divergence_active(97.5, 100.0, 45.0))
        self.assertFalse(divergence_active(90.0, 100.0, 30.0))


class WikiParseTests(unittest.TestCase):
    def test_parse_symbols_table(self):
        html = """
        <table class="wikitable">
          <tr><th>Symbol</th><th>Security</th></tr>
          <tr><td>AAPL</td><td>Apple</td></tr>
          <tr><td>BRK.B</td><td>Berkshire</td></tr>
          <tr><td>BF.B</td><td>Brown-Forman</td></tr>
        </table>
        """
        # Need >=400 for production path; parser itself returns what it finds.
        tickers = parse_sp500_tickers_from_html(html)
        self.assertEqual(tickers, ["AAPL", "BRK-B", "BF-B"])

    def test_parse_parsoid_symbol_link_header(self):
        html = """
        <table class="wikitable" id="constituents">
          <tr><th><a href="/wiki/Ticker_symbol">Symbol</a></th><th>Security</th></tr>
          <tr><td><a href="https://www.nyse.com/quote/XNYS:MMM">MMM</a></td><td>3M</td></tr>
          <tr><td>BRK.B</td><td>Berkshire</td></tr>
        </table>
        """
        self.assertEqual(parse_sp500_tickers_from_html(html), ["MMM", "BRK-B"])


class SeriesTests(unittest.TestCase):
    def test_pct_above_and_series(self):
        days = []
        start = date(2024, 1, 2)
        d = start
        while len(days) < 80:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)

        # Ticker A always above its rising SMA; B always below a falling SMA tip.
        closes = {
            "AAA": [(day, 100.0 + i) for i, day in enumerate(days)],
            "BBB": [(day, 200.0 - i * 0.5) for i, day in enumerate(days)],
        }
        # Pad with enough fake names so min_valid_day can pass when lowered.
        for i in range(10):
            closes[f"X{i}"] = [(day, 50.0 + (i % 3)) for day in days]

        tip = days[-1]
        pct, n = pct_above_ma(closes, tip, 50)
        self.assertIsNotNone(pct)
        self.assertGreater(n, 0)

        series = build_breadth_series(closes, spx_closes=[(day, 5000 + i) for i, day in enumerate(days)], min_valid_day=5)
        self.assertGreater(len(series), 10)
        self.assertIn("pct_above_50", series[-1])
        self.assertIn("pct_above_200", series[-1])


if __name__ == "__main__":
    unittest.main()
