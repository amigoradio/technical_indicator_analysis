from dataclasses import replace
from datetime import date, timedelta
import unittest
import re
from unittest.mock import patch

from stock_report.analysis import MacdResult, analyze, moving_average, strategy_one
from stock_report.config import Settings
from stock_report.data import FetchResult
from stock_report.models import DailyBar, Stock
from stock_report.report import render


def make_bars(closes, latest_volume=100):
    return [DailyBar(date(2026, 1, 1) + timedelta(days=index), close, close, close, close,
                     latest_volume if index == len(closes) - 1 else 100)
            for index, close in enumerate(closes)]


def make_macd(size, crossovers, histograms, dif_values=()):
    dif_history = (None,) * (size - len(dif_values)) + tuple(dif_values)
    return MacdResult(dif_history[-1], None, histograms[-1], crossovers[-1], "未知", dif_history,
                      tuple(crossovers), tuple(histograms))


class StrategyOneTests(unittest.TestCase):
    def test_weekly_report_uses_its_own_confirmation_window(self):
        bars = make_bars([101, 99, 99, 99, 99, 100, 99, 102])
        stock = FetchResult(Stock.parse("510300"), bars, "Fake")
        macd = make_macd(len(bars), ["金叉", "无", "无"], [1, 1, 1])
        env = {"EMAIL_SENDER": "test@qq.com", "EMAIL_PASSWORD": "test-password",
               "REPORT_FREQUENCY": "weekly", "STRATEGY_ONE_CONFIRMATION_BARS": "3"}
        for raw, expected_window, expected_action in (
            (None, 1, "不操作"), ("", 1, "不操作"), ("3", 3, "做多"), ("0", 1, "不操作")
        ):
            with self.subTest(raw=raw):
                values = dict(env)
                if raw is not None:
                    values["WEEKLY_STRATEGY_ONE_CONFIRMATION_BARS"] = raw
                with patch.dict("os.environ", values, clear=True):
                    settings = Settings.from_env()
                self.assertEqual(settings.strategy_one_confirmation_bars, expected_window)
                self.assertEqual(bool(settings.config_errors), raw == "0")
                with patch("stock_report.analysis.macd_indicator", return_value=macd):
                    _, body, _ = render([stock], bars[-1].date, frequency=settings.frequency,
                                        strategy_one_confirmation_bars=settings.strategy_one_confirmation_bars)
                self.assertIn(f"策略一（MACD）结论: {expected_action}", body)

    def test_secret_controls_confirmation_window_in_daily_report(self):
        bars = make_bars([101, 99, 99, 99, 99, 100, 99, 102])
        stock = FetchResult(Stock.parse("510300"), bars, "Fake")
        macd = make_macd(len(bars), ["金叉", "无", "无"], [1, 1, 1])
        env = {"EMAIL_SENDER": "test@qq.com", "EMAIL_PASSWORD": "test-password"}
        for raw, expected_window, expected_action in (
            (None, 3, "做多"), ("", 3, "做多"), ("2", 2, "不操作"), ("0", 3, "做多")
        ):
            with self.subTest(raw=raw):
                values = dict(env)
                if raw is not None:
                    values["STRATEGY_ONE_CONFIRMATION_BARS"] = raw
                with patch.dict("os.environ", values, clear=True):
                    settings = Settings.from_env()
                self.assertEqual(settings.strategy_one_confirmation_bars, expected_window)
                self.assertEqual(bool(settings.config_errors), raw == "0")
                with patch("stock_report.analysis.macd_indicator", return_value=macd):
                    _, body, _ = render([stock], bars[-1].date,
                                        strategy_one_confirmation_bars=settings.strategy_one_confirmation_bars)
                self.assertIn(f"策略一（MACD）结论: {expected_action}", body)

    def test_all_five_confirmations_score_ten_in_both_directions(self):
        for sign, crossover, position, expected in (
            (1, "金叉", "底部", (10, 0)),
            (-1, "死叉", "顶部", (0, 10)),
        ):
            with self.subTest(crossover=crossover):
                closes = [100] * 120 + [100 + sign * 5]
                bars = make_bars(closes, 120)
                extreme = "low" if sign > 0 else "high"
                bars[-9] = replace(bars[-9], **{extreme: 100 - sign * 10})
                bars[-3] = replace(bars[-3], **{extreme: 100 - sign * 15})
                dif_values = [0] * len(bars)
                dif_values[-9], dif_values[-3], dif_values[-1] = -3 * sign, -2 * sign, 2 * sign
                averages = {period: moving_average(closes, period) for period in (5, 10, 20)}
                macd = make_macd(len(closes), [crossover], [sign], dif_values)
                result = strategy_one(bars, averages, macd, position)
                self.assertEqual((result.long_score, result.short_score), expected)
                reasons = result.long_reasons or result.short_reasons
                divergence = "底背离" if sign > 0 else "顶背离"
                self.assertIn(f"交叉时DIF与价格{divergence}（+3分）", reasons)
                self.assertIn(f"处于区间{position}（+1分）", reasons)
                self.assertFalse(any("MA30" in reason for reason in reasons))
                self.assertTrue(any("前120根K线均量" in reason for reason in reasons))

                # The second pivot requires two following bars. At the earlier
                # cross it still needs one, so delayed strategy confirmation cannot score it.
                delayed = make_macd(len(closes), [crossover, "无"], [sign, sign], dif_values)
                delayed_result = strategy_one(bars, averages, delayed, position)
                self.assertEqual((delayed_result.long_score, delayed_result.short_score),
                                 (5, 0) if sign > 0 else (0, 5))
                self.assertFalse(any("背离" in reason for reason in
                                     delayed_result.long_reasons + delayed_result.short_reasons))

                stock = FetchResult(Stock.parse("510300"), bars, "Fake")
                for frequency in ("daily", "weekly"):
                    with patch("stock_report.analysis.macd_indicator", return_value=macd):
                        _, body, html = render([stock], bars[-1].date, frequency=frequency)
                    for output in (body, re.sub(r"<[^>]+>", "", html)):
                        self.assertIn("强度 9/10", output)
                        zero_axis_reason = "金叉位于零轴上方" if sign > 0 else "死叉位于零轴下方"
                        self.assertIn(f"{zero_axis_reason}（+2分）", output)
                        self.assertIn(f"交叉时DIF与价格{divergence}（+3分）", output)
                        self.assertIn("量能高于前120根K线均量（+1分）", output)

    def test_zero_axis_point_uses_dif_of_the_crossing_bar(self):
        for sign, crossover in ((1, "金叉"), (-1, "死叉")):
            closes = [100 + sign * (price - 100) for price in (101, 99, 99, 99, 99, 100, 99, 102)]
            bars = make_bars(closes)
            averages = {period: moving_average(closes, period) for period in (5, 10, 20)}
            for dif_at_cross, dif_at_confirmation, points in ((1, -1, 2), (-1, 1, 0), (0, 1, 0)):
                with self.subTest(crossover=crossover, dif_at_cross=dif_at_cross):
                    macd = make_macd(len(bars), [crossover, "无", "无"], [sign] * 3,
                                     [sign * dif_at_cross, sign, sign * dif_at_confirmation])
                    result = strategy_one(bars, averages, macd, "区间中部")
                    self.assertEqual(result.long_score if sign == 1 else result.short_score, points)
                    self.assertTrue(result.long_reasons if sign == 1 else result.short_reasons)

    def test_ma5_direction_and_zero_strength_signal(self):
        for closes, crossover, expected in (
            ([100] * 5 + [101], "金叉", "做多"),
            ([101, 99, 99, 99, 99, 100], "金叉", "不操作"),
            ([101, 99, 99, 99, 99, 101], "金叉", "不操作"),
            ([100] * 5 + [99], "死叉", "做空"),
            ([91, 100, 100, 104, 105, 101], "死叉", "不操作"),
            ([99, 101, 101, 101, 101, 99], "死叉", "不操作"),
        ):
            with self.subTest(crossover=crossover, close=closes[-1]):
                with patch("stock_report.analysis.macd_indicator",
                           return_value=make_macd(len(closes), [crossover], [1 if crossover == "金叉" else -1])):
                    result = analyze(make_bars(closes))
                self.assertEqual((result.long_score, result.short_score), (0, 0))
                self.assertEqual(result.strategy_one_action, expected)

    def test_report_preserves_zero_strength_bearish_signal(self):
        bars = make_bars([100] * 5 + [99])
        stock = FetchResult(Stock.parse("510300"), bars, "Fake")
        with patch("stock_report.analysis.macd_indicator",
                   return_value=make_macd(len(bars), ["死叉"], [-1])):
            _, body, html = render([stock], bars[-1].date)
        self.assertIn("策略一（MACD）结论: 做空", body)
        self.assertIn("做空（强度 0/10）", body)
        self.assertIn("强度 0/10", html)
        self.assertIn("做空", html)

    def test_confirmation_window_expires_and_requires_current_macd_direction(self):
        for sign, crossover, opposite, expected in ((1, "金叉", "死叉", "做多"), (-1, "死叉", "金叉", "做空")):
            prices = [101, 99, 99, 99, 99, 100, 99, 102]
            for crossings, histogram, action in (
                ([crossover, "无", "无"], [sign, sign, sign], expected),
                ([crossover, "无", "无"], [sign, sign, 0], "不操作"),
                ([crossover, "无", opposite], [sign, sign, -sign], "不操作"),
                ([crossover, "无", "无", "无"], [sign] * 4, "不操作"),
            ):
                with self.subTest(crossover=crossover, crossings=crossings, histogram=histogram):
                    closes = [100 + sign * (price - 100) for price in prices]
                    with patch("stock_report.analysis.macd_indicator",
                               return_value=make_macd(len(closes), crossings, histogram)):
                        self.assertEqual(analyze(make_bars(closes)).strategy_one_action, action)
                        self.assertEqual(analyze(make_bars(closes), frequency="weekly").strategy_one_action, "不操作")

    def test_cross_is_consumed_by_first_confirmation(self):
        for closes, crossings, histogram, expected in (
            ([100] * 5 + [101, 102], ["金叉", "无"], [1, 1], "不操作"),
            ([100] * 5 + [100, 101], ["金叉", "无"], [1, 1], "做多"),
            ([100] * 5 + [100, 101, 102], ["金叉", "无", "无"], [1, 1, 1], "不操作"),
        ):
            with self.subTest(closes=closes):
                with patch("stock_report.analysis.macd_indicator",
                           return_value=make_macd(len(closes), crossings, histogram)):
                    self.assertEqual(analyze(make_bars(closes)).strategy_one_action, expected)
