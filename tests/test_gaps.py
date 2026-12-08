import unittest

from stock_report.analysis import analyze, price_position
from stock_report.gaps import PriceZone, _key_zones, gap_signals
from tests.test_reversals import candles


PLATFORM = [(100, 105, 99, 101)] * 20 + [(101, 103, 100, 102)]
BREAKOUT = (106, 109, 106, 108)
STALL = (104, 105.5, 104, 104.5)
FAILURE = (108, 109, 102, 104)


class GapTests(unittest.TestCase):
    def test_platform_breakout_trial_continuation_and_failed_break_are_mirrored(self):
        pre_break = (103, 107, 102.5, 106)
        continuation = (108, 110, 107.5, 109)
        cases = (
            ([BREAKOUT], "向上突破跳空", "向下跌破跳空"),
            ([STALL], "向上跳空试探压力", "向下跳空试探支撑"),
            ([pre_break, continuation], "向上中继跳空", "向下中继跳空"),
            ([BREAKOUT, FAILURE], "向上跳空假突破（诱多）", "向下跳空假跌破（诱空）"),
            ([(106, 108, 102, 104)], "向上跳空假突破（诱多）", "向下跳空假跌破（诱空）"),
        )
        for tail, up, down in cases:
            for direction, expected in ((1, up), (-1, down)):
                with self.subTest(expected=expected):
                    self.assertEqual(gap_signals(candles(PLATFORM + tail, direction), 20, price_position), (expected,))

    def test_unrelated_gaps_and_old_failed_breaks_are_ignored(self):
        old = [(108, 109, 106.5, 108)] * 3
        cases = ([BREAKOUT, FAILURE, FAILURE], [BREAKOUT, *old, FAILURE], [(103, 104, 102, 103.5)],
                 [(104, 104.8, 104, 104.5)])
        for tail in cases:
            with self.subTest(tail=tail):
                self.assertEqual(gap_signals(candles(PLATFORM + tail), 20, price_position), ())

    def test_exhaustion_requires_acceleration_stage_and_quick_fill(self):
        closes = [100] * 10 + [101, 102, 103, 104, 105, 107, 109, 112, 115, 119, 123]
        trend = [(close, close + 1, close - 1, close) for close in closes]
        gap = (126, 129, 125, 128)
        partial_fill = (128, 129, 124.2, 125)
        full_fill = (125, 126, 122, 123)
        for direction, label in ((1, "向上衰竭跳空"), (-1, "向下衰竭跳空")):
            with self.subTest(direction=direction):
                pending = candles(trend + [gap, partial_fill], direction)
                self.assertNotIn(label, analyze(pending, 20).strategy_three.gaps)
                confirmed = candles(trend + [gap, partial_fill, full_fill], direction)
                self.assertIn(label, analyze(confirmed, 20).strategy_three.gaps)
                self.assertNotIn(label, analyze(confirmed, 60).strategy_three.gaps)

    def test_key_zones_include_confirmed_neckline_and_ma_cluster(self):
        # Two equal middle highs won't qualify as individual strict swing highs.
        closes = [111, 110, 108, 100, 104, 115, 115, 109, 104, 100, 106, 111]
        history = candles([(close, close + 0.5, close - 0.5, close) for close in closes])
        self.assertIn(PriceZone(115.5, 115.5), _key_zones(history, 1))
        self.assertTrue(any(zone.near < zone.far for zone in _key_zones(candles(PLATFORM), 1)))

    def test_email_shows_breakout_name_in_both_frequencies(self):
        from dataclasses import replace
        from stock_report.data import FetchResult
        from stock_report.models import Stock
        from stock_report.report import render

        for frequency, spacing in (("daily", 1), ("weekly", 7)):
            with self.subTest(frequency=frequency):
                bars = candles(PLATFORM + [BREAKOUT], spacing=spacing)
                bars[-1] = replace(bars[-1], volume=150)
                result = FetchResult(Stock.parse("600519"), bars, "Fake")
                _, text, html = render([result], bars[-1].date, range_days=20, frequency=frequency)
                self.assertIn("策略三（K线形态）结论：向上突破跳空[放量]", text)
                self.assertIn("策略三（K线形态）结论：</strong>向上突破跳空[放量]", html)
