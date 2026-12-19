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
from uuid import uuid4

from filelock import FileLock, Timeout

from stock_report.analysis import Analysis, analyze
from stock_report.config import DEFAULT_STRATEGY_ONE_CONFIRMATION_BARS, integer
from stock_report.data import provider_chain, request
from stock_report.models import HISTORY_BAR_LIMIT, DailyBar, Stock, validate_bars
from stock_report.reversals import CONFIRMATION_BARS

logger = logging.getLogger(__name__)
HORIZONS = (5, 10)
PRIMARY_HORIZON = 5
STRATEGY_ONE_MIN_TRADE_SCORE = 6
TRADE_WARMUP_DAYS = 60
WARMUP_STATUS = "预热期，不交易"
ACTIONS = {1: "看多", -1: "看空", 0: "不操作"}
STRATEGY_NAMES = {"1": "策略一", "2": "策略二", "3": "策略三"}
GAP_DIRECTIONS = {
    "向上突破跳空": 1, "向下跌破跳空": -1,
    "向上中继跳空": 1, "向下中继跳空": -1,
    "向上跳空试探压力": -1, "向下跳空试探支撑": 1,
    "向上跳空假突破（诱多）": -1, "向下跳空假跌破（诱空）": 1,
    "向上衰竭跳空": -1, "向下衰竭跳空": 1,
}
DETAIL_ID_COLUMNS = ("回测ID", "标的", "回测策略", "触发策略")
DETAIL_SIGNAL_COLUMNS = ("日期", "触发指标", "方向")
DETAIL_OUTCOME_COLUMNS = ("信号后5日涨跌幅%", "信号后10日涨跌幅%", "信号后5日结果",
                          "成交日期", "成交状态", "成交金额", "成交价", "已实现盈亏")
DETAIL_COLUMNS = (*DETAIL_SIGNAL_COLUMNS[:1], *DETAIL_ID_COLUMNS, *DETAIL_SIGNAL_COLUMNS[1:], *DETAIL_OUTCOME_COLUMNS)
LEGACY_ONE_DAY_COLUMN = "信号后1日涨跌幅%"
LEGACY_DETAIL_COLUMNS = (*DETAIL_SIGNAL_COLUMNS, LEGACY_ONE_DAY_COLUMN, *DETAIL_OUTCOME_COLUMNS)
PREVIOUS_DETAIL_COLUMNS = ("id", "回测ID", "标的", "回测策略", "触发策略", *DETAIL_SIGNAL_COLUMNS,
                           *DETAIL_OUTCOME_COLUMNS)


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
    strategy_one_confirmation_bars: int = DEFAULT_STRATEGY_ONE_CONFIRMATION_BARS
    stop_loss_pct: float = 0.0

    @property
    def history_limit(self) -> int:
        return max(HISTORY_BAR_LIMIT, self.range_days + CONFIRMATION_BARS + 4,
                   self.strategy_one_confirmation_bars + 20)

    @property
    def history_lookback(self) -> timedelta:
        limit = self.history_limit
        return timedelta(days=200 if limit == HISTORY_BAR_LIMIT else limit * 2)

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
        stop_loss_pct = number("stop_loss_pct", 0)
        if not 0 <= stop_loss_pct < 100:
            raise ValueError("stop_loss_pct 必须大于等于 0 且小于 100")
        if (amount <= 0 or (capital != 0 and amount > capital)
                or capital < 0 or type(days) is not int or not 10 <= days <= 360
                or not 0 <= fee < 10000 or not 0 <= slippage < 10000):
            raise ValueError("交易金额、资金、周期或交易成本超出有效范围")
        output = path.parent / raw.get("output_dir", "backtest_output")
        history = path.parent / raw["history_csv"] if "history_csv" in raw else None
        if history and history.resolve() in {(output / name).resolve() for name in ("dayDetail.csv", "summary.csv")}:
            raise ValueError("历史行情文件和输出文件不能使用同一路径")
        confirmation_bars = integer("STRATEGY_ONE_CONFIRMATION_BARS", DEFAULT_STRATEGY_ONE_CONFIRMATION_BARS,
                                    1, 360)
        return cls(Stock.parse(raw["stock"]), start, end, raw["system_version"],
                   "".join(sorted(strategies)), amount, capital, days, fee, slippage, output, history,
                   confirmation_bars, stop_loss_pct)


def load_history(config: Config) -> tuple[list[DailyBar], str]:
    if config.history_csv:
        with config.history_csv.open(encoding="utf-8-sig", newline="") as file:
            bars = [DailyBar(date.fromisoformat(row["date"]), float(row["open"]), float(row["high"]),
                             float(row["low"]), float(row["close"]), float(row["volume"]))
                    for row in csv.DictReader(file)]
        return validate_bars(bars, config.end, allow_previous=True), f"本地前复权CSV {config.history_csv.name}"

    start = config.start - config.history_lookback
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


def strategy_one_direction(analysis: Analysis) -> int:
    """Read the strategy's trigger reasons, which are present even at zero strength."""
    if analysis.long_reasons:
        return 1
    if analysis.short_reasons:
        return -1
    return 0


def signal_labels(analysis: Analysis, strategies: str) -> list[tuple[str, int]]:
    """Read daily-close signals, mapping strategy three's advisory labels to direction."""
    labels = []
    directions = {"做多": 1, "做空": -1}
    if "1" in strategies and (direction := strategy_one_direction(analysis)):
        reasons = analysis.long_reasons if direction > 0 else analysis.short_reasons
        score = analysis.long_score if direction > 0 else analysis.short_score
        if score >= STRATEGY_ONE_MIN_TRADE_SCORE:
            labels.append(("策略一·" + "、".join(reasons), direction))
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
    is_stop: bool = False
    buy_amount_ratio: float = 1.0


class Portfolio:
    def __init__(self, config: Config):
        self.cash = config.initial_capital
        self.unlimited = config.initial_capital == 0
        self.required_capital = 0.0
        self.shares = 0.0
        self.lots: deque[tuple[float, float]] = deque()
        self.trade_amount = config.trade_amount
        self.fee = config.fee_bps / 10000
        self.slippage = config.slippage_bps / 10000
        self.stop_loss = config.stop_loss_pct / 100

    def stop_price(self) -> float | None:
        if not self.stop_loss or not self.lots:
            return None
        basis = sum(quantity * unit_cost for quantity, unit_cost in self.lots)
        return basis / self.shares * (1 - self.stop_loss)

    def execute(self, event: Event, bar: DailyBar, *, stop_price: float | None = None) -> None:
        reference_price = bar.open if stop_price is None else min(bar.open, stop_price)
        price = reference_price * (1 + event.direction * self.slippage)
        target_amount = self.trade_amount
        if event.direction > 0:
            notional = target_amount * event.buy_amount_ratio
            cost = notional * (1 + self.fee)
            if not self.unlimited and self.cash < cost:
                event.status = "资金不足"
                return
            shares = notional / price
            self.lots.append((shares, cost / shares))
            self.cash -= cost
            if self.unlimited:
                self.required_capital = max(self.required_capital, -self.cash)
            self.shares += shares
        else:
            if not self.lots:
                event.status = "无持仓"
                return
            shares = self.shares if event.is_stop else min(self.shares, target_amount / price)
            notional = shares * price
            proceeds = notional * (1 - self.fee)
            remaining, basis = shares, 0.0
            while self.lots and (event.is_stop or remaining > 0):
                quantity, unit_cost = self.lots.popleft()
                consumed = quantity if event.is_stop else min(quantity, remaining)
                basis += consumed * unit_cost
                remaining -= consumed
                if quantity > consumed:
                    self.lots.appendleft((quantity - consumed, unit_cost))
            self.shares = sum(quantity for quantity, _ in self.lots)
            self.cash += proceeds
            event.realized = proceeds - basis
        event.filled_on, event.notional = bar.date, notional
        event.execution_price = price
        event.status = "止损卖出" if event.is_stop else "买入" if event.direction > 0 else "卖出"

    def execute_stop(self, index: int, bar: DailyBar, stop_price: float) -> Event:
        event = Event(index, ("持仓止损",), -1, {}, is_stop=True)
        self.execute(event, bar, stop_price=stop_price)
        return event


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
    window = config.history_limit
    lookback = config.history_lookback
    portfolio = Portfolio(config)
    equity = [config.initial_capital]
    events = []
    warmup = 0
    for index, (bar, history_index) in enumerate(zip(bars, trading_indices)):
        pending = (events[-1] if events and events[-1].index == index - 1
                   and events[-1].status == "待执行" else None)
        stop_price = portfolio.stop_price()
        if stop_price is not None and bar.open <= stop_price:
            events.append(portfolio.execute_stop(index, bar, stop_price))
            if pending is not None:
                pending.status = "开盘止损取消"
        else:
            if pending is not None:
                portfolio.execute(pending, bar)
            stop_price = portfolio.stop_price()
            if stop_price is not None and bar.low <= stop_price:
                events.append(portfolio.execute_stop(index, bar, stop_price))
        equity.append(portfolio.cash + portfolio.shares * bar.close)
        stop = history_index + 1
        start = max(stop - window, bisect_left(dates, bar.date - lookback))
        if index == 0:
            warmup = history_index - start
        analysis = analyze(history[start:stop], config.range_days, frequency="daily",
                           strategy_one_confirmation_bars=config.strategy_one_confirmation_bars)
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
        if (bar.date - config.start).days < TRADE_WARMUP_DAYS:
            status = WARMUP_STATUS
        elif direction:
            status = "待执行" if index + 1 < len(bars) else "区间内无后续成交日"
        half_amount_buy = (direction == 1 and "1" in config.strategies and analysis.long_reasons
                           and analysis.long_score == STRATEGY_ONE_MIN_TRADE_SCORE)
        events.append(Event(index, tuple(dict.fromkeys(label for label, _ in labels)), direction, future,
                            status=status, buy_amount_ratio=0.5 if half_amount_buy else 1.0))
    if portfolio.unlimited:
        equity = [value + portfolio.required_capital for value in equity]
    return bars, events, equity, warmup


def signal_results(bars: list[DailyBar], events: list[Event], start: int, end: int) -> tuple[list[float], float | None]:
    eligible = [event for event in events
                if not event.is_stop and event.direction and event.status != WARMUP_STATUS
                and start <= event.index < end - PRIMARY_HORIZON]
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
    signals = [event for event in events if not event.is_stop]
    realized = [event.realized for event in events if event.realized is not None]
    profits = [value for value in realized if value > 1e-8]
    losses = [value for value in realized if value < -1e-8]
    avg_win, avg_loss = (mean(profits) if profits else None), (mean(losses) if losses else None)
    daily_returns = [value / previous - 1 for previous, value in zip(equity, equity[1:]) if previous > 0]
    volatility = stdev(daily_returns) if len(daily_returns) > 1 else 0
    peak, drawdown = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            drawdown = max(drawdown, 1 - value / peak)
    performance = equity[-1] / equity[0] if equity and equity[0] > 0 else None
    active_start = next((index for index, bar in enumerate(bars)
                         if (bar.date - config.start).days >= TRADE_WARMUP_DAYS), count)
    signed, baseline = signal_results(bars, events, active_start, count)
    coverage_complete = coverage_matches(config, bars[0].date, bars[-1].date)
    correct = sum(value > 1e-12 for value in signed)
    result = {
        "标的": config.stock.code, "开始时间": config.start, "结束时间": config.end,
        "实际首日": bars[0].date, "实际末日": bars[-1].date, "交易日数": count,
        "系统版本": config.version, "策略": config.strategies,
        "行情来源": source, "区间覆盖": "首尾在容差内" if coverage_complete else "首尾覆盖有缺口",
        "周期窗口": config.range_days, "预热根数": warmup,
        "策略一交叉确认根数": config.strategy_one_confirmation_bars,
        "策略一交易最低强度": STRATEGY_ONE_MIN_TRADE_SCORE if "1" in config.strategies else None,
        "初始本金": config.initial_capital, "每次交易金额": config.trade_amount,
        "手续费基点": config.fee_bps, "滑点基点": config.slippage_bps,
        "止损比例%": config.stop_loss_pct,
        "止损笔数": sum(event.is_stop for event in events),
        "期末权益": round(equity[-1], 8), "累计盈亏": round(equity[-1] - equity[0], 8),
        "累计收益%": percent(performance - 1) if performance is not None else None,
        "年化收益%": percent(performance ** (252 / max(1, count - active_start)) - 1)
        if performance is not None and count > active_start else None,
        "胜率%": percent(len(profits) / len(realized)) if realized else None,
        "盈亏比": round(avg_win / -avg_loss, 8) if avg_win is not None and avg_loss is not None else None,
        "平均每笔盈利": avg_win, "平均每笔亏损": avg_loss, "已实现盈亏": round(sum(realized), 8),
        "买入笔数": sum(event.status == "买入" for event in events),
        "卖出笔数": len(realized), "未成交方向信号数": sum(
            event.direction != 0 and event.filled_on is None and event.status != WARMUP_STATUS
            for event in events),
        "最大回撤%": percent(drawdown) if performance is not None else None,
        "夏普比率": round(mean(daily_returns) / volatility * sqrt(252), 8) if volatility else None,
        "总信号数量": len(signals), "方向信号数量": sum(bool(event.direction) for event in signals),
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
    result["有效交易日数"] = count - active_start
    result["预热期信号数"] = sum(event.status == WARMUP_STATUS for event in events)
    result["收益计算本金"] = round(equity[0], 8) if equity else None
    return result


def triggered_strategies(labels: str) -> str:
    names = {label.partition("·")[0] for label in labels.split(" | ")}
    return "+".join(code for code, name in STRATEGY_NAMES.items() if name in names)


def detail_rows(config: Config, run_id: str, bars: list[DailyBar], events: list[Event]):
    for event in events:
        outcome = None if event.is_stop else forward_return(bars, event.index, PRIMARY_HORIZON, executable=True)
        outcome_label = None
        if event.direction and outcome is not None and event.status != WARMUP_STATUS:
            outcome_label = "成功" if event.direction * outcome > 1e-12 else "假信号"
        labels = " | ".join(event.labels)
        day = bars[event.index].date
        yield dict(zip(DETAIL_COLUMNS, (day, run_id, config.stock.code, config.strategies,
                   triggered_strategies(labels), labels, ACTIONS[event.direction],
                   *(percent(event.future.get(horizon)) for horizon in HORIZONS), outcome_label, event.filled_on, event.status,
                   event.notional, event.execution_price, event.realized)))


def append_detail(path: Path, rows) -> None:
    existing = []
    if path.exists() and path.stat().st_size:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            columns = tuple(reader.fieldnames or ())
            if columns not in (LEGACY_DETAIL_COLUMNS, PREVIOUS_DETAIL_COLUMNS, DETAIL_COLUMNS):
                raise ValueError(f"{path.name} 表头无法识别")
            legacy_run = f"legacy-{uuid4().hex}" if columns == LEGACY_DETAIL_COLUMNS else None
            for index, row in enumerate(reader, 1):
                if None in row or None in row.values():
                    raise ValueError(f"{path.name} 第 {index + 1} 行列数不匹配")
                row.pop(LEGACY_ONE_DAY_COLUMN, None)
                row.pop("id", None)
                if legacy_run:
                    row.update(回测ID=legacy_run,
                               标的="", 回测策略="", 触发策略=triggered_strategies(row["触发指标"]))
                existing.append(row)
    write_csv(path, DETAIL_COLUMNS, (*existing, *rows))


def append_summary(path: Path, summary: dict) -> None:
    rows, columns = [], tuple(summary)
    if path.exists() and path.stat().st_size:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            old_columns = tuple(reader.fieldnames or ())
            if not old_columns or len(old_columns) != len(set(old_columns)):
                raise ValueError(f"{path.name} 表头无法识别")
            columns += tuple(column for column in old_columns if column not in columns)
            rows.extend(reader)
    rows.append(summary)
    write_csv(path, columns, rows)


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
        if warmup < config.history_limit - 1:
            logger.warning("首个回测日前的日报窗口里有 %s 根日K，初期指标可能缺少预热数据", warmup)
        if not coverage_matches(config, bars[0].date, bars[-1].date):
            logger.warning("实际成交日覆盖 %s 至 %s，请核对上市、停牌或来源覆盖", bars[0].date, bars[-1].date)
        summary = summarize(config, bars, events, equity, warmup, source)
        config.output_dir.mkdir(parents=True, exist_ok=True)
        run_id = uuid4().hex
        summary["回测ID"] = run_id
        with FileLock(config.output_dir / ".backtest.lock", timeout=10):
            append_detail(config.output_dir / "dayDetail.csv", detail_rows(config, run_id, bars, events))
            append_summary(config.output_dir / "summary.csv", summary)
    except (OSError, Timeout, TypeError, ValueError, KeyError) as exc:
        logger.error("回测失败 %s", exc)
        return 1
    logger.info("已写入 %s，%d 个交易日，%d 个信号日，%d 次止损",
                config.output_dir, len(bars), summary["总信号数量"], summary["止损笔数"])
    return 0
