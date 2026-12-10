"""Local, chronological replay of the daily-close analysis."""

import argparse
from bisect import bisect_left
from collections import deque
import csv
from dataclasses import dataclass
from datetime import date, timedelta
import logging
from math import isfinite, sqrt
from pathlib import Path
from statistics import mean, stdev
from tempfile import NamedTemporaryFile
import tomllib

from .analysis import Analysis, analyze
from .config import integer
from .data import daily_history_lookback, history_bar_limit, provider_chain, request
from .models import DailyBar, Stock, validate_bars

logger = logging.getLogger(__name__)
HORIZONS = (1, 5, 10)
PRIMARY_HORIZON = 5
ACTIONS = {1: "看多", -1: "看空", 0: "不操作"}
GAP_DIRECTIONS = {
    "向上突破跳空": 1, "向下跌破跳空": -1,
    "向上中继跳空": 1, "向下中继跳空": -1,
    "向上跳空试探压力": -1, "向下跳空试探支撑": 1,
    "向上跳空假突破（诱多）": -1, "向下跳空假跌破（诱空）": 1,
    "向上衰竭跳空": -1, "向下衰竭跳空": 1,
}
DETAIL_COLUMNS = ("日期", "触发指标", "方向", "信号后1日涨跌幅%", "信号后5日涨跌幅%", "信号后10日涨跌幅%",
                  "信号后5日结果", "成交日期", "成交状态", "成交金额", "成交价", "已实现盈亏")


@dataclass(frozen=True)
class Config:
    stock: Stock
    start: date
    end: date
    version: str
    strategies: str
    trade_amount: float
    initial_capital: float
    range_days: int
    fee_bps: float
    slippage_bps: float
    output_dir: Path
    history_csv: Path | None

    @classmethod
    def read(cls, path: Path) -> "Config":
        with path.open("rb") as file:
            raw = tomllib.load(file)
        required = {"stock", "start_date", "end_date", "system_version", "strategies", "trade_amount"}
        if missing := required - raw.keys():
            raise ValueError(f"缺少配置字段 {', '.join(sorted(missing))}")

        def number(key, default=None):
            value = raw.get(key, default)
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"{key} 必须是有限数值")
            return float(value)

        if not isinstance(raw["stock"], str) or not isinstance(raw["system_version"], str) or not raw["system_version"].strip():
            raise ValueError("stock 和 system_version 必须为非空字符串")
        start, end = (date.fromisoformat(str(raw[key])) for key in ("start_date", "end_date"))
        if not start <= end:
            raise ValueError("开始时间不能晚于结束时间")
        strategies = str(raw["strategies"])
        if not strategies or set(strategies) - set("123") or len(set(strategies)) != len(strategies):
            raise ValueError("strategies 请选择 1、2、3 或其组合，例如 123")
        amount = number("trade_amount")
        capital = number("initial_capital", amount * 10)
        days = raw["range_days"] if "range_days" in raw else integer("PRICE_RANGE_DAYS", 60, 10, 360)
        fee, slippage = number("fee_bps", 0), number("slippage_bps", 0)
        if (not 0 < amount <= capital or type(days) is not int or not 10 <= days <= 360
                or not 0 <= fee < 10000 or not 0 <= slippage < 10000):
            raise ValueError("交易金额、资金、周期或交易成本超出有效范围")
        output = path.parent / raw.get("output_dir", "backtest_output")
        history = path.parent / raw["history_csv"] if "history_csv" in raw else None
        if history and history.resolve() in {(output / name).resolve() for name in ("dayDetail.csv", "summary.csv")}:
            raise ValueError("历史行情文件和输出文件不能使用同一路径")
        return cls(Stock.parse(raw["stock"]), start, end, raw["system_version"],
                   "".join(sorted(strategies)), amount, capital, days, fee, slippage, output, history)


def load_history(config: Config) -> tuple[list[DailyBar], str]:
    if config.history_csv:
        with config.history_csv.open(encoding="utf-8-sig", newline="") as file:
            bars = [DailyBar(date.fromisoformat(row["date"]), float(row["open"]), float(row["high"]),
                             float(row["low"]), float(row["close"]), float(row["volume"]))
                    for row in csv.DictReader(file)]
        return validate_bars(bars, config.end, allow_previous=True), f"本地前复权CSV {config.history_csv.name}"

    start = config.start - daily_history_lookback(history_bar_limit(config.range_days))
    timeout = integer("DATA_REQUEST_TIMEOUT", 60, 5, 300)
    best_partial = None
    best_coverage = 0
    for provider in provider_chain(config.stock):
        try:
            bars = request(provider, config.stock, start, config.end, timeout)
            bars = validate_bars(bars, config.end, allow_previous=True)
            trading_dates = [bar.date for bar in bars if bar.date >= config.start and bar.volume > 0]
            if not trading_dates:
                raise ValueError("回测区间无成交行情")
            if coverage_matches(config, trading_dates[0], trading_dates[-1]):
                return bars, provider.name
            logger.warning("%s 行情覆盖 %s 至 %s，尝试其他来源", provider.name, trading_dates[0], trading_dates[-1])
            if len(trading_dates) > best_coverage:
                best_partial = (bars, provider.name)
                best_coverage = len(trading_dates)
        except (RuntimeError, TimeoutError, ValueError, OSError) as exc:
            logger.warning("%s 历史行情不可用（%s）", provider.name, exc)
    if best_partial:
        return best_partial
    raise ValueError("无法获取历史行情，可在配置里指定前复权 history_csv")


def coverage_matches(config: Config, first: date, last: date) -> bool:
    # Holidays, listing dates and suspensions can differ across exchanges.
    tolerance = timedelta(days=14)
    return first - config.start <= tolerance and config.end - last <= tolerance


def signal_labels(analysis: Analysis, strategies: str) -> list[tuple[str, int]]:
    """Read daily-close signals, mapping strategy three's advisory labels to direction."""
    labels = []
    directions = {"做多": 1, "做空": -1}
    if "1" in strategies and analysis.strategy_one_action in directions:
        reasons = analysis.long_reasons if analysis.long_score else analysis.short_reasons
        labels.append(("策略一·" + "、".join(reasons), directions[analysis.strategy_one_action]))
    if "2" in strategies and analysis.strategy_two.action in directions:
        labels.append(("策略二·" + analysis.strategy_two.reason, directions[analysis.strategy_two.action]))
    if "3" in strategies:
        result = analysis.strategy_three
        for pattern in result.signals:
            label = pattern.name + ("[跳空]" if pattern.body_gap else "")
            if pattern.crossed_levels:
                label += "[共振]"
            labels.append(("策略三·" + label, pattern.direction))
        for label in result.gaps:
            labels.append(("策略三·" + label, GAP_DIRECTIONS.get(label.removesuffix("[放量]"), 0)))
        if result.nine_turn:
            direction = {"达成上涨九转": -1, "达成下跌九转": 1}.get(result.nine_turn, 0)
            labels.append(("策略三·" + result.nine_turn, direction))
    return labels


@dataclass
class Event:
    index: int
    labels: tuple[str, ...]
    direction: int
    future: dict[int, float]
    filled_on: date | None = None
    status: str = "不操作"
    notional: float | None = None
    execution_price: float | None = None
    realized: float | None = None


class Portfolio:
    def __init__(self, config: Config):
        self.cash = config.initial_capital
        self.shares = 0.0
        self.lots: deque[tuple[float, float]] = deque()
        self.trade_amount = config.trade_amount
        self.fee = config.fee_bps / 10000
        self.slippage = config.slippage_bps / 10000

    def execute(self, event: Event, bar: DailyBar) -> None:
        price = bar.open * (1 + event.direction * self.slippage)
        if event.direction > 0:
            notional = self.trade_amount
            cost = notional * (1 + self.fee)
            if self.cash < cost:
                event.status = "资金不足"
                return
            shares = notional / price
            self.lots.append((shares, cost / shares))
            self.cash -= cost
            self.shares += shares
        else:
            if not self.lots:
                event.status = "无持仓"
                return
            shares = min(self.shares, self.trade_amount / price)
            notional = shares * price
            proceeds = notional * (1 - self.fee)
            remaining, basis = shares, 0.0
            while self.lots and remaining > 0:
                quantity, unit_cost = self.lots.popleft()
                consumed = min(quantity, remaining)
                basis += consumed * unit_cost
                remaining -= consumed
                if quantity > consumed:
                    self.lots.appendleft((quantity - consumed, unit_cost))
            self.shares = sum(quantity for quantity, _ in self.lots)
            self.cash += proceeds
            event.realized = proceeds - basis
        event.filled_on, event.notional = bar.date, notional
        event.execution_price, event.status = price, "买入" if event.direction > 0 else "卖出"


def forward_return(bars: list[DailyBar], index: int, horizon: int, *, executable: bool = False) -> float | None:
    if index + horizon >= len(bars):
        return None
    entry = bars[index + 1].open if executable else bars[index].close
    return bars[index + horizon].close / entry - 1


def replay(config: Config, history: list[DailyBar]) -> tuple[list[DailyBar], list[Event], list[float], int]:
    history = validate_bars(history, config.end, allow_previous=True)
    dates = [bar.date for bar in history]
    trading_indices = [index for index, bar in enumerate(history) if bar.date >= config.start and bar.volume > 0]
    bars = [history[index] for index in trading_indices]
    if not bars:
        raise ValueError("回测区间没有实际成交的日 K")
    window = history_bar_limit(config.range_days)
    lookback = daily_history_lookback(window)
    portfolio = Portfolio(config)
    equity = [config.initial_capital]
    events = []
    warmup = 0
    for index, (bar, history_index) in enumerate(zip(bars, trading_indices)):
        if events and events[-1].index == index - 1 and events[-1].direction:
            portfolio.execute(events[-1], bar)
        equity.append(portfolio.cash + portfolio.shares * bar.close)
        stop = history_index + 1
        start = max(stop - window, bisect_left(dates, bar.date - lookback))
        if index == 0:
            warmup = history_index - start
        analysis = analyze(history[start:stop], config.range_days, frequency="daily")
        labels = signal_labels(analysis, config.strategies)
        if not labels:
            continue
        directions = {direction for _, direction in labels if direction}
        direction = next(iter(directions)) if len(directions) == 1 else 0
        future = {}
        for horizon in HORIZONS:
            value = forward_return(bars, index, horizon)
            if value is not None:
                future[horizon] = value
        status = "多空冲突" if len(directions) > 1 else "不操作"
        if direction:
            status = "待执行" if index + 1 < len(bars) else "区间内无后续成交日"
        events.append(Event(index, tuple(dict.fromkeys(label for label, _ in labels)), direction, future, status=status))
    return bars, events, equity, warmup


def signal_results(bars: list[DailyBar], events: list[Event], start: int, end: int) -> tuple[list[float], float | None]:
    eligible = [event for event in events if event.direction and start <= event.index < end - PRIMARY_HORIZON]
    signed = [event.direction * forward_return(bars, event.index, PRIMARY_HORIZON, executable=True)
              for event in eligible]
    if not signed:
        return signed, None
    baseline = mean(forward_return(bars, index, PRIMARY_HORIZON, executable=True)
                    for index in range(start, end - PRIMARY_HORIZON))
    direction_mix = mean(event.direction for event in eligible)
    return signed, direction_mix * baseline


def percent(value: float | None):
    return None if value is None else round(value * 100, 8)


def summarize(config: Config, bars: list[DailyBar], events: list[Event], equity: list[float],
              warmup: int, source: str) -> dict:
    count = len(bars)
    realized = [event.realized for event in events if event.realized is not None]
    profits = [value for value in realized if value > 1e-8]
    losses = [value for value in realized if value < -1e-8]
    avg_win, avg_loss = (mean(profits) if profits else None), (mean(losses) if losses else None)
    daily_returns = [value / previous - 1 for previous, value in zip(equity, equity[1:])]
    volatility = stdev(daily_returns) if len(daily_returns) > 1 else 0
    peak, drawdown = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value / peak)
    performance = equity[-1] / equity[0]
    signed, baseline = signal_results(bars, events, 0, count)
    coverage_complete = coverage_matches(config, bars[0].date, bars[-1].date)
    correct = sum(value > 1e-12 for value in signed)
    result = {
        "标的": config.stock.code, "开始时间": config.start, "结束时间": config.end,
        "实际首日": bars[0].date, "实际末日": bars[-1].date, "交易日数": count,
        "系统版本": config.version, "策略": config.strategies,
        "行情来源": source, "区间覆盖": "首尾在容差内" if coverage_complete else "首尾覆盖有缺口",
        "周期窗口": config.range_days, "预热根数": warmup,
        "初始本金": config.initial_capital, "每次交易金额": config.trade_amount,
        "手续费基点": config.fee_bps, "滑点基点": config.slippage_bps,
        "期末权益": round(equity[-1], 8), "累计盈亏": round(equity[-1] - equity[0], 8),
        "累计收益%": percent(performance - 1), "年化收益%": percent(performance ** (252 / count) - 1),
        "胜率%": percent(len(profits) / len(realized)) if realized else None,
        "盈亏比": round(avg_win / -avg_loss, 8) if avg_win is not None and avg_loss is not None else None,
        "平均每笔盈利": avg_win, "平均每笔亏损": avg_loss, "已实现盈亏": round(sum(realized), 8),
        "买入笔数": sum(event.status == "买入" for event in events),
        "卖出笔数": len(realized), "未成交方向信号数": sum(event.direction != 0 and event.filled_on is None for event in events),
        "最大回撤%": percent(drawdown),
        "夏普比率": round(mean(daily_returns) / volatility * sqrt(252), 8) if volatility else None,
        "总信号数量": len(events), "方向信号数量": sum(bool(event.direction) for event in events),
        "可评价信号数量": len(signed), "成功信号数量": correct,
        "假信号比例%": percent(1 - correct / len(signed)) if signed else None,
        "信号平均方向收益%": percent(mean(signed)) if signed else None,
        "基准平均方向收益%": percent(baseline),
        "整体较基准增量百分点": percent(mean(signed) - baseline) if signed else None,
    }
    folds = (("前60%", 0, count * 3 // 5), ("后段一", count * 3 // 5, count * 4 // 5),
             ("后段二", count * 4 // 5, count))
    improvements = []
    for name, start, end in folds:
        values, baseline = signal_results(bars, events, start, end)
        signal_mean = mean(values) if values else None
        lift = signal_mean - baseline if values else None
        improvements.append((len(values), lift))
        result[f"{name}开始"] = bars[start].date if start < end else None
        result[f"{name}结束"] = bars[end - 1].date if start < end else None
        result[f"{name}可评价信号数"] = len(values)
        result[f"{name}命中率%"] = percent(sum(value > 1e-12 for value in values) / len(values)) if values else None
        result[f"{name}信号平均方向收益%"] = percent(signal_mean)
        result[f"{name}基准平均方向收益%"] = percent(baseline)
        result[f"{name}较基准增量百分点"] = percent(lift)
    if not coverage_complete:
        audit = "首尾行情覆盖有缺口，核对实际区间后再判断"
    elif any(size < 15 for size, _ in improvements):
        audit = "样本不足，各段至少需要15个可评价方向信号"
    else:
        first, middle, last = (lift for _, lift in improvements)
        if first > 0 and (middle <= 0 or last <= 0):
            audit = "早段有优势，后段优势消失，存在过拟合或市场变化风险"
        elif first > 0 and middle > 0 and last > 0:
            audit = "三段均优于基准，表现方向一致"
        else:
            audit = "三段未显示持续的基准增量"
    result["过拟合检查"] = audit
    return result


def detail_rows(bars: list[DailyBar], events: list[Event]):
    for event in events:
        outcome = forward_return(bars, event.index, PRIMARY_HORIZON, executable=True)
        outcome_label = None
        if event.direction and outcome is not None:
            outcome_label = "成功" if event.direction * outcome > 1e-12 else "假信号"
        yield dict(zip(DETAIL_COLUMNS, (bars[event.index].date, " | ".join(event.labels), ACTIONS[event.direction],
                   *(percent(event.future.get(day)) for day in HORIZONS), outcome_label, event.filled_on, event.status,
                   event.notional, event.execution_price, event.realized)))


def write_csv(path: Path, columns, rows) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=path.parent, delete=False) as file:
        staged = Path(file.name)
        try:
            writer = csv.DictWriter(file, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
            file.close()
            staged.replace(path)
        finally:
            file.close()
            staged.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按日重放日报策略并生成本地回测 CSV")
    parser.add_argument("config", type=Path, help="TOML 配置文件")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = Config.read(args.config)
        history, source = load_history(config)
        bars, events, equity, warmup = replay(config, history)
        if warmup < history_bar_limit(config.range_days) - 1:
            logger.warning("首个回测日前的日报窗口里有 %s 根日K，初期指标可能缺少预热数据", warmup)
        if not coverage_matches(config, bars[0].date, bars[-1].date):
            logger.warning("实际成交日覆盖 %s 至 %s，请核对上市、停牌或来源覆盖", bars[0].date, bars[-1].date)
        summary = summarize(config, bars, events, equity, warmup, source)
        config.output_dir.mkdir(parents=True, exist_ok=True)
        write_csv(config.output_dir / "dayDetail.csv", DETAIL_COLUMNS, detail_rows(bars, events))
        write_csv(config.output_dir / "summary.csv", tuple(summary), [summary])
    except (OSError, TypeError, ValueError, KeyError) as exc:
        logger.error("回测失败 %s", exc)
        return 1
    logger.info("已写入 %s，%d 个交易日，%d 个信号日", config.output_dir, len(bars), len(events))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
