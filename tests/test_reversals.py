from datetime import date, timedelta
import unittest

from stock_report.analysis import analyze
from stock_report.models import DailyBar, Stock
from stock_report.reversals import _crossed_levels, _patterns


def candles(rows, direction=1, spacing=1):
    first = date(2026, 1, 1)
    bars = []
    for i, (open_, high, low, close) in enumerate(rows):
        if direction < 0:
            open_, high, low, close = 200 - open_, 200 - low, 200 - high, 200 - close
        bars.append(DailyBar(first + timedelta(days=i * spacing), open_, high, low, close, 100))
    return bars


BASE = [(close, close + 0.5, close - 0.5, close) for close in range(120, 109, -1)]
STAR = [(108, 108.5, 98, 100), (98, 101, 95, 99), (101, 110, 98, 109)]


class ReversalTests(unittest.TestCase):
    def test_shape_catalog(self):
        cases = (
            ("看涨吞没", "看跌吞没", [(108, 109, 99, 100), (99, 111, 98, 110)], 2),
            ("曙光初现", "乌云盖顶", [(108, 109, 99, 100), (99, 116, 98, 104)], 2),
            ("看涨孕线", "看跌孕线", [(108, 109, 99, 100), (102, 106, 101, 103)], 2),
            ("镊子底", "镊子顶", [(108, 109, 98, 100), (101, 107, 98, 106)], 2),
            ("红三兵", "三只乌鸦", [(100, 105.5, 99, 105), (103, 109, 102, 108), (106, 112, 105, 111)], 3),
            ("多方炮", "空方炮", [(100, 106, 99, 105), (105, 106, 102, 103), (103, 110, 102, 109)], 3),
            ("早晨之星", "黄昏之星", [STAR[0], (98, 101, 95, 100), STAR[2]], 3),
            ("上涨两颗星", "下跌三颗星", [(100, 109, 99, 108), (108, 110, 107, 109), (109, 110, 107, 108)], 3),
            ("塔形底", "塔形顶", [(108, 109, 99, 100), *((100, 102, 99, 101),) * 3, (101, 110, 100, 109)], 5),
            ("仙人指路", None, [(100, 108, 99, 102)], 1),
            (None, "墓碑线", [(101, 110, 101, 101)], 1),
        )
        for bullish, bearish, rows, size in cases:
            if bullish:
                with self.subTest(name=bullish):
                    self.assertIn((bullish, size), _patterns(candles(rows), 1))
            if bearish:
                with self.subTest(name=bearish):
                    if bearish == "墓碑线":
                        self.assertIn((bearish, 1), _patterns(candles(rows), -1))
                    elif bearish == "下跌三颗星":
                        self.assertIn((bearish, 4), _patterns(candles(rows + [rows[-1]], -1), -1))
                    else:
                        self.assertIn((bearish, size), _patterns(candles(rows, -1), -1))

    def test_strict_engulf_open_and_close_based_half_body(self):
        first = (108, 109, 99, 100)
        for direction, engulf, piercing in ((1, "看涨吞没", "曙光初现"), (-1, "看跌吞没", "乌云盖顶")):
            with self.subTest(direction=direction):
                def names(last):
                    return {name for name, _ in _patterns(candles([first, last], direction), direction)}

                self.assertNotIn(engulf, names((100, 111, 99, 110)))
                self.assertNotIn(engulf, names((99, 111, 98, 108)))
                self.assertNotIn(piercing, names((99, 115, 98, 103.9)))
                self.assertNotIn(piercing, names((99, 115, 98, 108)))
                self.assertIn(piercing, names((99, 115, 98, 104)))

    def test_position_at_formation_excludes_midrange_and_survives_departure(self):
        midrange = [(close, close + 1, close - 1, close) for close in (40, 180) * 5]
        for direction, name in ((1, "早晨之星"), (-1, "黄昏之星")):
            with self.subTest(direction=direction):
                good = analyze(candles(BASE + STAR, direction), 10)
                self.assertEqual(good.range_position, "区间中部")
                self.assertEqual([s.body_gap for s in good.strategy_three.signals if s.name == name], [True])
                touching = [STAR[0], (98, 101, 95, 100), STAR[2]]
                signals = analyze(candles(BASE + touching, direction), 10).strategy_three.signals
                self.assertEqual([s.body_gap for s in signals if s.name == name], [False])
                middle = analyze(candles(midrange + STAR, direction), 10)
                self.assertNotIn(name, [signal.name for signal in middle.strategy_three.signals])
                self.assertFalse(analyze(candles(STAR, direction), 10).strategy_three.signals)

    def test_confluence_requires_two_categories_and_records_later_bar(self):
        # A narrow platform and Fibonacci levels are established before the star completes.
        platform = [(close, close + 0.1, close - 0.1, close) for close in
                    [105, 104.5, 104, 103.5, 103, 102.5, 102, 102, 101, 101, 101, 100.5]]
        star = [(103, 103.1, 100.9, 101), (100.8, 101.1, 100.5, 100.8), (101, 102.35, 100.9, 102.3)]
        cross = (102.3, 106.2, 102.2, 106)
        for direction, name in ((1, "早晨之星"), (-1, "黄昏之星")):
            with self.subTest(direction=direction):
                bars = candles(platform + star + [cross], direction)
                signals = analyze(bars, 10).strategy_three.signals
                signal = next(signal for signal in signals if signal.name == name)
                self.assertEqual(signal.formed_on, bars[-2].date)
                self.assertTrue(any(level.startswith("平台") for level in signal.crossed_levels))
                self.assertTrue(any(level.startswith("黄金分割") for level in signal.crossed_levels))
                same_bar = candles(platform + star[:2] + [(101, 106.2, 100.9, 106)], direction)
                immediate = next(signal for signal in analyze(same_bar, 10).strategy_three.signals
                                 if signal.name == name)
                self.assertEqual(immediate.formed_on, same_bar[-1].date)
                self.assertTrue(immediate.crossed_levels)
                wick_only = candles(platform + star + [(102.3, 106.2, 102.2, 102.4)], direction)
                self.assertFalse(_crossed_levels(wick_only, [b.close for b in wick_only], len(wick_only) - 2, 10, direction))
                one_category = candles(platform + star + [(102.3, 103, 102.2, 102.9)], direction)
                self.assertFalse(_crossed_levels(one_category, [b.close for b in one_category], len(one_category) - 2, 10, direction))
                expired = candles(platform + star + [(102.3, 102.4, 102.2, 102.3)] * 3 + [cross], direction)
                invalidated = candles(platform + star + [(102.3, 102.4, 99, 100), cross], direction)
                for rejected in (expired, invalidated):
                    self.assertNotIn(name, [s.name for s in analyze(rejected, 10).strategy_three.signals])

    def test_daily_and_weekly_email_render_the_strategy(self):
        from stock_report.data import FetchResult
        from stock_report.report import render

        for frequency, spacing, unit in (("daily", 1, "日K"), ("weekly", 7, "周K")):
            for direction, stage, label in ((1, "底部", "早晨之星[跳空]"), (-1, "顶部", "黄昏之星[跳空]")):
                with self.subTest(frequency=frequency, direction=direction):
                    bars = candles(BASE + STAR, direction=direction, spacing=spacing)
                    result = FetchResult(Stock.parse("600519"), bars, "Fake")
                    _, text, html = render([result], bars[-1].date, range_days=10, frequency=frequency)
                    for body in (text, html):
                        self.assertIn("策略三（阶段反转", body)
                        self.assertIn(f"阶段{stage}", body)
                        self.assertEqual(body.count(label), 2)
                        self.assertIn(f"10根{unit}股价位置百分比", body)
