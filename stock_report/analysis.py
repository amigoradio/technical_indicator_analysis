"""Provider-independent analysis for the closing reports."""

from dataclasses import dataclass
from .config import DEFAULT_STRATEGY_ONE_CONFIRMATION_BARS, DEFAULT_WEEKLY_STRATEGY_ONE_CONFIRMATION_BARS
from .models import DailyBar
from .indicators import (
    AlignmentResult, SarResult, TrendResult, moving_average_alignment,
    price_divergence_signals, price_divergences, sar_indicator, trend_indicators,
)
from .reversals import ReversalResult, strategy_three
from .strategies import DirectionSignal, strategy_two

STRATEGY_ONE_WEIGHTS = {
    "alignment": 3,
    "divergence": 3,
    "zero_axis": 2,
    "volume": 1,
    "position": 1,
}
STRATEGY_ONE_MAX_SCORE = sum(STRATEGY_ONE_WEIGHTS.values())


@dataclass(frozen=True)
class MacdResult:
    macd: float | None
    signal: float | None
    histogram: float | None
    crossover: str
    zone: str
    dif_history: tuple[float | None, ...] = ()
    crossover_history: tuple[str, ...] = ()
    histogram_history: tuple[float | None, ...] = ()


@dataclass(frozen=True)
class StrategyResult:
    long_score: int
    short_score: int
    long_reasons: tuple[str, ...]
    short_reasons: tuple[str, ...]


@dataclass(frozen=True)
class Analysis:
    latest: DailyBar
    change_pct: float | None
    moving_averages: dict[int, float | None]
    macd: float | None
    macd_signal: float | None
    macd_histogram: float | None
    macd_crossover: str
    macd_cross: str
    macd_zone: str
    range_days: int
    range_percentile: float | None
    range_position: str
    volume_ma120: float | None
    volume_above_ma120: bool | None
    volume_above_ma120_three_days: bool | None
    long_score: int
    short_score: int
    long_reasons: tuple[str, ...]
    short_reasons: tuple[str, ...]
    sar: SarResult
    alignment: AlignmentResult
    strategy_two: DirectionSignal
    trend: TrendResult
    macd_divergences: tuple[str, ...] = ()
    rsi_divergences: tuple[str, ...] = ()
    strategy_three: ReversalResult = ReversalResult()
    volume_trend: str = ""

    @property
    def strategy_one_action(self) -> str:
        return "做多" if self.long_reasons else "做空" if self.short_reasons else "不操作"

    @property
    def strategy_one_action(self) -> str:
        return "做多" if self.long_score else "做空" if self.short_score else "不操作"


def moving_average(values: list[float], period: int) -> float | None:
    """Return the latest simple moving average, or None if history is short."""
    return sum(values[-period:]) / period if len(values) >= period else None


def ema_series(values: list[float], period: int) -> list[float | None]:
    if len(values) < period:
        return [None] * len(values)
    result: list[float | None] = [None] * (period - 1)
    current = sum(values[:period]) / period
    result.append(current)
    alpha = 2 / (period + 1)
    for value in values[period:]:
        current = value * alpha + current * (1 - alpha)
        result.append(current)
    return result


def macd_indicator(closes: list[float]) -> MacdResult:
    fast, slow = ema_series(closes, 5), ema_series(closes, 10)
    macd_values = [f - s if f is not None and s is not None else None for f, s in zip(fast, slow)]
    compact = [value for value in macd_values if value is not None]
    signal_compact = ema_series(compact, 3)
    signals = [None] * (len(macd_values) - len(signal_compact)) + signal_compact
    macd = macd_values[-1] if macd_values else None
    signal = signals[-1] if signals else None
    histograms = tuple(dif - dea if dif is not None and dea is not None else None
                       for dif, dea in zip(macd_values, signals))
    histogram = histograms[-1] if histograms else None
    crossovers = ["无"] * len(closes)
    # A touch does not count as a cross until DIF moves to the opposite side.
    last_side = 0
    for index, (dif, dea) in enumerate(zip(macd_values, signals)):
        if dif is None or dea is None or dif == dea:
            continue
        side = 1 if dif > dea else -1
        if last_side == -side:
            crossovers[index] = "金叉" if side > 0 else "死叉"
        last_side = side
    zone = "0轴上方" if macd is not None and macd >= 0 else "0轴下方" if macd is not None else "未知"
    crossover = crossovers[-1] if crossovers else "无"
    return MacdResult(macd, signal, histogram, crossover, zone,
                      tuple(macd_values), tuple(crossovers), histograms)


def macd_price_divergences(bars: list[DailyBar], macd: MacdResult) -> tuple[str, ...]:
    """Mark a confirmed divergence after two subsequent matching crossings."""
    labels = []
    for divergence in price_divergence_signals(bars, macd.dif_history):
        target_cross = "金叉" if divergence.label == "底背离" else "死叉"
        later_crosses = macd.crossover_history[divergence.confirmed_at + 1:]
        label = divergence.label + "*" if later_crosses.count(target_cross) >= 2 else divergence.label
        labels.append(label)
    return tuple(labels)


def volume_average(volumes: list[float], period: int, *, exclude_latest: bool = True) -> float | None:
    values = volumes[:-1] if exclude_latest else volumes
    # If a listing has fewer historical sessions, use every available session
    # rather than fabricating a missing value. Suspended days are absent from
    # provider responses and therefore naturally excluded.
    return sum(values[-period:]) / min(period, len(values)) if values else None


def _position_thresholds(days: int) -> tuple[float, float]:
    if days <= 20:
        low = 20.0
    elif days <= 60:
        low = 20.0 + (days - 20) * -2.0 / 40
    else:
        low = 18.0 + (days - 60) * -3.0 / 60
    return low, 100.0 - low


def price_position(closes: list[float], days: int) -> tuple[float | None, str]:
    if not 10 <= days <= 360:
        raise ValueError("range_days 必须在 10 到 360 之间")
    window = closes[-days:]
    if len(window) < days or max(window) == min(window):
        return None, "数据不足"
    percentile = (window[-1] - min(window)) / (max(window) - min(window)) * 100
    low, high = _position_thresholds(days)
    return percentile, "底部" if percentile <= low else "顶部" if percentile >= high else "区间中部"


def _strategy_one_confirmation(closes: list[float], latest_ma5: float | None, macd: MacdResult,
                               confirmation_bars: int) -> tuple[str, int] | None:
    crossovers = macd.crossover_history or (macd.crossover,)
    histograms = macd.histogram_history or (macd.histogram,)
    latest = len(closes) - 1
    window = crossovers[-confirmation_bars:]
    # The most recent cross replaces any pending confirmation in the other direction.
    for age, crossover in enumerate(reversed(window)):
        if crossover in ("金叉", "死叉"):
            break
    else:
        return None

    direction = 1 if crossover == "金叉" else -1
    for index in range(max(5, latest - age), latest + 1):
        offset = latest - index + 1
        histogram = histograms[-offset] if offset <= len(histograms) else None
        if histogram is None or direction * histogram <= 0:
            continue
        ma5 = latest_ma5 if index == latest else moving_average(closes[index - 4:index + 1], 5)
        previous_ma5 = moving_average(closes[index - 5:index], 5)
        if ma5 is None or previous_ma5 is None:
            continue
        if direction * (closes[index] - ma5) > 0 and direction * (ma5 - previous_ma5) > 0:
            # A match on an earlier bar already consumed this cross.
            return (crossover, age) if index == latest else None
    return None


def strategy_one(bars: list[DailyBar], averages: dict[int, float | None], macd: MacdResult,
                 position: str, *, frequency: str = "daily",
                 confirmation_bars: int | None = None) -> StrategyResult:
    closes = [bar.close for bar in bars]
    volumes = [bar.volume for bar in bars]
    ma5 = averages[5]
    if confirmation_bars is None:
        confirmation_bars = (DEFAULT_WEEKLY_STRATEGY_ONE_CONFIRMATION_BARS if frequency == "weekly"
                             else DEFAULT_STRATEGY_ONE_CONFIRMATION_BARS)
    confirmation = _strategy_one_confirmation(closes, ma5, macd, confirmation_bars)
    if confirmation is None or ma5 is None:
        return StrategyResult(0, 0, (), ())
    crossover, crossover_age = confirmation

    ma10, ma20 = averages[10], averages[20]
    average120 = volume_average(volumes, 120)
    bonuses: list[tuple[str, str]] = []
    dif_history = macd.dif_history or (macd.macd,)
    crossover_dif = dif_history[-1 - crossover_age] if crossover_age < len(dif_history) else None
    if crossover_dif is not None:
        if crossover == "金叉" and crossover_dif > 0:
            bonuses.append(("zero_axis", "金叉位于零轴上方"))
        elif crossover == "死叉" and crossover_dif < 0:
            bonuses.append(("zero_axis", "死叉位于零轴下方"))
    if average120 is not None and volumes[-1] > average120:
        bonuses.append(("volume", "量能高于前120根K线均量"))
    cross_end = len(bars) - crossover_age
    target_divergence = "底背离" if crossover == "金叉" else "顶背离"
    if len(macd.dif_history) == len(bars) and target_divergence in price_divergences(
        bars[:cross_end], macd.dif_history[:cross_end]
    ):
        bonuses.append(("divergence", f"交叉时DIF与价格{target_divergence}"))
    bullish = crossover == "金叉"
    if ma10 is not None and ma20 is not None:
        if bullish and ma5 > ma10 > ma20:
            bonuses.append(("alignment", "MA5、MA10、MA20多头排列"))
        elif not bullish and ma5 < ma10 < ma20:
            bonuses.append(("alignment", "MA5、MA10、MA20空头排列"))
    if position == ("底部" if bullish else "顶部"):
        bonuses.append(("position", f"处于区间{position}"))
    score = sum(STRATEGY_ONE_WEIGHTS[key] for key, _ in bonuses)
    reasons = tuple(f"{reason}（+{STRATEGY_ONE_WEIGHTS[key]}分）" for key, reason in bonuses)
    if bullish:
        return StrategyResult(score, 0, ("金叉+收盘价高于MA5+MA5上行", *reasons), ())
    return StrategyResult(0, score, (), ("死叉+收盘价低于MA5+MA5下行", *reasons))


def analyze(bars: list[DailyBar], range_days: int = 60, *, frequency: str = "daily",
            strategy_one_confirmation_bars: int | None = None) -> Analysis:
    if not bars:
        raise ValueError("分析需要至少一根日 K")
    ordered = sorted(bars, key=lambda bar: bar.date)
    latest, closes = ordered[-1], [bar.close for bar in ordered]
    averages = {period: moving_average(closes, period) for period in (5, 10, 20)}
    macd = macd_indicator(closes)
    percentile, position = price_position(closes, range_days)
    strategy = strategy_one(ordered, averages, macd, position, frequency=frequency,
                            confirmation_bars=strategy_one_confirmation_bars)
    volumes = [bar.volume for bar in ordered]
    average120 = volume_average(volumes, 120)
    above_today = volumes[-1] > average120 if average120 is not None else None
    above_three = None
    if len(volumes) >= 123:
        above_three = all(volumes[index] > sum(volumes[index - 120:index]) / 120
                          for index in range(len(volumes) - 3, len(volumes)))
    volume_trend = ""
    if len(volumes) >= 4:
        first, second, third, fourth = volumes[-4:]
        if first < second < third < fourth:
            volume_trend = "连续放量"
        elif first > second > third > fourth:
            volume_trend = "连续缩量"
    previous = ordered[-2].close if len(ordered) > 1 else None
    sar = sar_indicator(ordered)
    alignment = moving_average_alignment(ordered)
    trend = trend_indicators(ordered)
    return Analysis(latest, (latest.close / previous - 1) * 100 if previous else None, averages,
                    macd.macd, macd.signal, macd.histogram,
                    f"{macd.zone}{macd.crossover}" if macd.crossover != "无" else macd.zone, macd.crossover, macd.zone,
                    range_days, percentile, position, average120, above_today, above_three,
                    strategy.long_score, strategy.short_score, strategy.long_reasons, strategy.short_reasons,
                    sar, alignment, strategy_two(sar, alignment, trend, latest.close,
                                                  above_today), trend,
                    macd_price_divergences(ordered, macd),
                    price_divergences(ordered, trend.rsi_history),
                    strategy_three(ordered, range_days, price_position, frequency=frequency),
                    volume_trend=volume_trend)
