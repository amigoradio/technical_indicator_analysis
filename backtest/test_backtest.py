import csv
from dataclasses import replace
from datetime import date, timedelta
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backtest import replay as backtest
from stock_report.analysis import analyze
from stock_report.data import PROVIDERS
from stock_report.models import DailyBar, Stock
from stock_report.reversals import ReversalResult


DAY = date(2024, 1, 2)


def bar(offset, open_=10, close=10):
    return DailyBar(DAY + timedelta(days=offset), open_, max(open_, close), min(open_, close), close, 100)


def config(end=10):
    return backtest.Config(Stock.parse("510300"), DAY, DAY + timedelta(days=end), "test",
                           "123", 100, 1000, 60, 0, 0,
                           Path("unused"), None)


class BacktestTests(unittest.TestCase):
    def test_stop_loss_closes_entire_position_and_is_excluded_from_signals(self):
        selected = replace(config(63), stop_loss_pct=10)
        for opening, expected in ((10, 9), (8, 8)):
            with self.subTest(opening=opening):
                bars = [bar(61), bar(62), replace(bar(63, opening, 10), low=8)]
                with patch.object(backtest, "signal_labels", side_effect=[
                    [("策略一·测试", 1)], [("策略一·测试", 1)], [],
                ]):
                    traded_bars, events, equity, warmup = backtest.replay(selected, bars)
                self.assertEqual(events[-1].status, "止损卖出")
                self.assertEqual(events[-1].execution_price, expected)
                self.assertEqual(events[-1].notional, expected * (20 if opening == 10 else 10))
                summary = backtest.summarize(selected, traded_bars, events, equity, warmup, "test")
                self.assertEqual(summary["止损笔数"], 1)
                self.assertEqual(summary["总信号数量"], 2)
                self.assertEqual(summary["累计盈亏"], -20)
                if opening == 8:
                    self.assertEqual(events[1].status, "开盘止损取消")

    def test_strategy_one_filters_both_directions_below_six_points(self):
        daily = analyze([bar(0)])
        for strength in (0, 5, 6, 7, 10):
            long = replace(daily, long_score=strength, long_reasons=("多头条件",))
            short = replace(daily, short_score=strength, short_reasons=("空头条件",))
            expected_long = [("策略一·多头条件", 1)] if strength >= 6 else []
            expected_short = [("策略一·空头条件", -1)] if strength >= 6 else []
            self.assertEqual(backtest.signal_labels(long, "1"), expected_long)
            self.assertEqual(backtest.signal_labels(short, "1"), expected_short)

    def test_replay_buys_half_at_six_points_and_sells_full_target(self):
        daily = analyze([bar(61)])
        long = replace(daily, long_score=6, long_reasons=("多头条件",))
        short = replace(daily, short_score=6, short_reasons=("空头条件",))
        analyses = [replace(long, long_score=5), long, replace(long, long_score=7), short, daily]
        bars = [bar(offset) for offset in range(61, 66)]
        with patch.object(backtest, "analyze", side_effect=analyses):
            _, events, _, _ = backtest.replay(replace(config(65), strategies="1"), bars)
        self.assertEqual([event.status for event in events], ["买入", "买入", "卖出"])
        self.assertEqual([event.filled_on for event in events], [bar(63).date, bar(64).date, bar(65).date])
        self.assertEqual([event.notional for event in events], [50, 100, 100])

    def test_replay_uses_daily_analysis_and_only_bars_available_at_each_close(self):
        bars = [bar(index) for index in range(-145, 11)]
        with patch.object(backtest, "analyze", wraps=analyze) as analyze_call:
            backtest.replay(config(), bars)
        self.assertEqual(analyze_call.call_count, 11)
        for index, call in enumerate(analyze_call.call_args_list):
            window = call.args[0]
            self.assertEqual(len(window), 123)
            self.assertEqual(window[-1].date, DAY + timedelta(days=index))
            self.assertEqual(call.kwargs, {"frequency": "daily", "strategy_one_confirmation_bars": 3})

    def test_confirmation_setting_expands_history_and_is_passed_to_analysis(self):
        with patch.dict(os.environ, {"STRATEGY_ONE_CONFIRMATION_BARS": "150"}):
            selected = backtest.Config.read(Path(__file__).with_name("backtest.example.toml"))
        selected = replace(selected, start=DAY, end=DAY)
        bars = [bar(index) for index in range(-180, 1)]
        with patch.object(backtest, "analyze", wraps=analyze) as analyze_call:
            backtest.replay(selected, bars)
        self.assertEqual(analyze_call.call_args.args[0], bars[-170:])
        self.assertEqual(analyze_call.call_args.kwargs["strategy_one_confirmation_bars"], 150)

    def test_replay_preserves_zero_volume_history_but_skips_suspended_session(self):
        bars = [bar(-201), bar(-200), bar(0), replace(bar(1), volume=0), bar(2)]
        messages = [[("买入提醒", 1)], []]
        with (patch.object(backtest, "TRADE_WARMUP_DAYS", 0),
              patch.object(backtest, "analyze", wraps=analyze) as analyze_call,
              patch.object(backtest, "signal_labels", side_effect=messages)):
            _, events, _, warmup = backtest.replay(config(2), bars)
        self.assertEqual(warmup, 1)
        self.assertEqual(analyze_call.call_args_list[0].args[0], bars[1:3])
        self.assertEqual(analyze_call.call_args_list[1].args[0], bars[2:])
        self.assertEqual(events[0].filled_on, bar(2).date)

    def test_history_falls_back_from_truncated_provider(self):
        selected = config(90)
        partial = [bar(i) for i in range(30, 91)]
        complete = [bar(i) for i in range(-120, 91)]
        providers = PROVIDERS[-2:]
        with (patch.object(backtest, "provider_chain", return_value=providers),
              patch.object(backtest, "request", side_effect=[partial, complete]) as request_call):
            history, source = backtest.load_history(selected)
        self.assertEqual(request_call.call_count, 2)
        self.assertEqual(history, complete)
        self.assertEqual(source, providers[-1].name)

    def test_trade_at_next_open_fifo_conflict_and_signal_returns(self):
        bars = [bar(0), bar(1, 20, 21), bar(2, 25, 23), bar(3, 20, 20), bar(4, 20, 21),
                bar(5, 21, 22), bar(6, 22, 23), bar(7, 23, 24)]
        messages = [[("买入提醒", 1)], [("卖出提醒", -1)], [("多", 1), ("空", -1)], [], [], [], [], [("末日", 1)]]
        with (patch.object(backtest, "TRADE_WARMUP_DAYS", 0),
              patch.object(backtest, "signal_labels", side_effect=messages)):
            evaluated, events, equity, _ = backtest.replay(config(7), bars)
        self.assertEqual([event.status for event in events], ["买入", "卖出", "多空冲突", "区间内无后续成交日"])
        self.assertEqual(events[0].filled_on, bar(1).date)
        self.assertEqual(events[0].execution_price, 20)
        self.assertAlmostEqual(events[1].realized, 20)
        self.assertAlmostEqual(equity[-1], 1024)
        self.assertNotIn(1, events[0].future)
        self.assertAlmostEqual(events[0].future[5], 1.2)
        self.assertNotIn(10, events[0].future)
        with patch.object(backtest, "TRADE_WARMUP_DAYS", 0):
            summary = backtest.summarize(config(7), evaluated, events, equity, 0, "test")
        self.assertAlmostEqual(summary["累计收益%"], 2.4)
        self.assertEqual(summary["总信号数量"], 4)
        self.assertEqual(summary["成功信号数量"], 2)
        self.assertEqual(summary["胜率%"], 100)
        self.assertIn("样本不足", summary["过拟合检查"])

    def test_gap_and_nine_turn_directions_and_strategy_selection(self):
        daily = analyze([bar(0)])
        result = ReversalResult(nine_turn="达成上涨九转", gaps=("向上突破跳空[放量]", "向下衰竭跳空"))
        labeled = replace(daily, strategy_three=result)
        self.assertEqual([direction for _, direction in backtest.signal_labels(labeled, "3")], [1, 1, -1])
        self.assertEqual(backtest.signal_labels(labeled, "12"), [])

    def test_temporal_comparison_excludes_observations_crossing_boundary(self):
        bars = [bar(i, 10 + i, 10 + i) for i in range(25)]
        events = [backtest.Event(i, ("test",), 1, {}) for i in (0, 4, 5, 9, 10)]
        results, benchmark = backtest.signal_results(bars, events, 0, 10)
        self.assertEqual(len(results), 2)
        expected_benchmark = sum(backtest.forward_return(bars, i, 5, executable=True) for i in range(5)) / 5
        self.assertAlmostEqual(benchmark, expected_benchmark)

    def test_deteriorating_benchmark_lift_flags_overfit_risk(self):
        bars = [bar(i) for i in range(110)]
        values = [([0.02] * 60, 0.01), ([0.03] * 30, 0.01),
                  ([0.02] * 15, 0.01), ([0.005] * 15, 0.01)]
        with patch.object(backtest, "signal_results", side_effect=values):
            result = backtest.summarize(config(109), bars, [], [1000] * 111, 120, "test")
        self.assertEqual(result["前60%较基准增量百分点"], 2)
        self.assertEqual(result["后段二较基准增量百分点"], -0.5)
        self.assertIn("存在过拟合或市场变化风险", result["过拟合检查"])

    def test_cli_writes_real_csvs_from_local_history(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config.toml").write_text('stock="510300"\nstart_date=2024-01-02\nend_date=2024-01-13\n'
                                             'system_version="test"\n'
                                             'strategies="3"\ntrade_amount=100\nhistory_csv="input.csv"\n', encoding="utf-8")
            with (root / "input.csv").open("w", newline="", encoding="utf-8") as file:
                writer = csv.writer(file)
                writer.writerow(["date", "open", "high", "low", "close", "volume"])
                for index in range(-5, 12):
                    b = bar(index, 100 + index, 100 + index)
                    writer.writerow([b.date, b.open, b.high, b.low, b.close, b.volume])
            command = [sys.executable, "-B", "-m", "backtest", str(root / "config.toml")]
            process = subprocess.run(command, capture_output=True, timeout=15)
            self.assertEqual(process.returncode, 0, process.stderr)
            destination = root / "backtest_output"
            with (destination / "dayDetail.csv").open(encoding="utf-8-sig", newline="") as file:
                reader = csv.DictReader(file)
                details = list(reader)
                self.assertEqual([column for column in reader.fieldnames if column.endswith("涨跌幅%")],
                                 ["信号后5日涨跌幅%", "信号后10日涨跌幅%"])
            with (destination / "summary.csv").open(encoding="utf-8-sig", newline="") as file:
                summary = next(csv.DictReader(file))
            self.assertTrue(details)
            self.assertIn("达成上涨九转", details[0]["触发指标"])
            self.assertEqual(details[0]["成交状态"], backtest.WARMUP_STATUS)
            self.assertEqual(summary["总信号数量"], str(len(details)))

    def test_append_detail_migrates_previous_headers_and_preserves_rows(self):
        five_day, ten_day = "信号后5日涨跌幅%", "信号后10日涨跌幅%"
        for columns in (backtest.LEGACY_DETAIL_COLUMNS, backtest.PREVIOUS_DETAIL_COLUMNS):
            with self.subTest(columns=columns), TemporaryDirectory() as folder:
                path = Path(folder) / "dayDetail.csv"
                old = {column: "" for column in columns}
                old.update({"日期": "2024-01-02", "触发指标": "策略一·测试", five_day: "2", ten_day: "3"})
                if backtest.LEGACY_ONE_DAY_COLUMN in old:
                    old[backtest.LEGACY_ONE_DAY_COLUMN] = "1"
                if "id" in old:
                    old.update(id="old", 回测ID="old-run")
                backtest.write_csv(path, columns, [old])
                new = {"日期": "2024-01-03", "回测ID": "new-run", five_day: "4", ten_day: "5"}
                backtest.append_detail(path, [new])
                with path.open(encoding="utf-8-sig", newline="") as file:
                    reader = csv.DictReader(file)
                    rows = list(reader)
                    self.assertEqual(tuple(reader.fieldnames), backtest.DETAIL_COLUMNS)
                self.assertEqual([(row[five_day], row[ten_day]) for row in rows], [("2", "3"), ("4", "5")])
                self.assertEqual(rows[0]["日期"], "2024-01-02")
                self.assertEqual(rows[1]["日期"], "2024-01-03")
                if "id" in old:
                    self.assertEqual(rows[0]["回测ID"], "old-run")
                else:
                    self.assertEqual(rows[0]["触发策略"], "1")

    def test_zero_initial_capital_is_unlimited_and_results_are_append_only(self):
        raw = ('stock="510300"\nstart_date=2024-01-02\nend_date=2024-01-03\n'
               'system_version="test"\nstrategies="1"\ntrade_amount=100\ninitial_capital=0\n')
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text(raw, encoding="utf-8")
            parsed = backtest.Config.read(path)
            self.assertEqual(parsed.initial_capital, 0)
            portfolio = backtest.Portfolio(parsed)
            event = backtest.Event(0, ("策略一·测试",), 1, {}, status="待执行")
            portfolio.execute(event, bar(1, 10, 10))
            self.assertEqual(event.status, "买入")
            self.assertLess(portfolio.cash, 0)

            output = Path(folder) / "summary.csv"
            first = {"标的": "510300", "策略": "1", "回测ID": "one"}
            second = {"标的": "510300", "策略": "2", "回测ID": "two"}
            backtest.append_summary(output, first)
            backtest.append_summary(output, second)
            with output.open(encoding="utf-8-sig", newline="") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual([row["回测ID"] for row in rows], ["one", "two"])
