"""Strategy three: stage reversals, breakout confluence, and the daily nine-turn sequence."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from .gaps import gap_signals
from .indicators import nine_turn_streak
from .models import DailyBar


CONFIRMATION_BARS = 3
IMPORTANT_MAS = (20, 60, 120)
FIBONACCI_RATIOS = (0.236, 0.382, 0.5, 0.618, 0.786)


@dataclass(frozen=True)
class ReversalSignal:
    name: str
    direction: int
    formed_on: date
    stage_percentile: float
    crossed_levels: tuple[str, ...] = ()
    body_gap: bool = False


@dataclass(frozen=True)
class ReversalResult:
    signals: tuple[ReversalSignal, ...] = ()
    nine_turn: str | None = None
    gaps: tuple[str, ...] = ()


@dataclass(frozen=True)
class Candle:
    open: float
    high: float
    low: float
    close: float

    @property
    def bottom(self) -> float:
        return min(self.open, self.close)

    @property
    def top(self) -> float:
        return max(self.open, self.close)

    @property
    def body(self) -> float:
        return self.top - self.bottom

    @property
    def long(self) -> bool:
        return self.body > 0 and self.body >= 0.6 * (self.high - self.low)


def _pair_patterns(first: Candle, last: Candle, bullish: bool) -> list[tuple[str, int]]:
    patterns = []
    if first.close < first.open and last.close > last.open:
        if last.open < first.close and last.close > first.open:
            patterns.append(("看涨吞没" if bullish else "看跌吞没", 2))
        midpoint = (first.open + first.close) / 2
        if first.long and last.open < first.close and midpoint <= last.close < first.open:
            patterns.append(("曙光初现" if bullish else "乌云盖顶", 2))
    # Compare the lows (the mirrored highs for a bearish setup). Opposite
    # colors are common, but a higher close also confirms a same-color retest.
    if (last.close > first.close
            and abs(first.low - last.low) <= 0.003 * min(abs(first.low), abs(last.low))):
        patterns.append(("镊子底" if bullish else "镊子顶", 2))
    if (first.close < first.open and first.long and last.body <= first.body / 2
            and first.bottom <= last.bottom <= last.top <= first.top):
        patterns.append(("看涨孕线" if bullish else "看跌孕线", 2))
    return patterns


def _triple_patterns(first: Candle, middle: Candle, last: Candle,
                     bullish: bool) -> list[tuple[str, int]]:
    patterns = []
    three_soldiers = all(bar.close > bar.open and bar.long for bar in (first, middle, last))
    if (three_soldiers and first.close < middle.close < last.close
            and first.open <= middle.open <= first.close and middle.open <= last.open <= middle.close
            and all(bar.high - bar.close <= bar.body * 0.3 for bar in (first, middle, last))):
        patterns.append(("红三兵" if bullish else "三只乌鸦", 3))
    if (first.close > first.open and middle.close < middle.open and last.close > last.open
            and middle.body < min(first.body, last.body) and last.close > first.close):
        patterns.append(("多方炮" if bullish else "空方炮", 3))
    if (first.close < first.open and first.long and middle.body <= first.body / 2
            and middle.top <= (first.open + first.close) / 2
            and last.close > last.open and last.long and last.body >= first.body / 2
            and last.close >= (first.open + first.close) / 2):
        patterns.append(("早晨之星" if bullish else "黄昏之星", 3))
    return patterns


def _patterns(bars: list[DailyBar], direction: int) -> list[tuple[str, int]]:
    # Reflect prices for bearish patterns so shared comparisons remain exact mirrors.
    bullish = direction > 0
    candles = [Candle(b.open, b.high, b.low, b.close) if bullish
               else Candle(-b.open, -b.low, -b.high, -b.close) for b in bars]
    last = candles[-1]
    patterns = []
    if bullish and last.body > 0 and last.high - last.top >= 2 * last.body:
        if last.bottom - last.low <= last.body:
            patterns.append(("仙人指路", 1))
    if not bullish and last.high > last.low:
        span = last.high - last.low
        if last.high - last.bottom <= 0.1 * span and last.top - last.low >= 0.7 * span:
            patterns.append(("墓碑线", 1))
    if len(candles) >= 2:
        patterns.extend(_pair_patterns(*candles[-2:], bullish))
    if len(candles) >= 3:
        patterns.extend(_triple_patterns(*candles[-3:], bullish))

    star_count = 2 if bullish else 3
    if len(candles) > star_count:
        impulse = candles[-star_count - 1]
        stars = candles[-star_count:]
        if (impulse.close > impulse.open and impulse.long
                and all(star.body <= impulse.body / 3 and star.bottom >= impulse.close - impulse.body / 4
                        for star in stars)
                and max(star.high for star in stars) - min(star.low for star in stars) <= impulse.body):
            patterns.append(("上涨两颗星" if bullish else "下跌三颗星", star_count + 1))

    if last.close > last.open and last.long:
        for size in range(5, len(candles) + 1):
            first = candles[-size]
            if not first.long or first.close >= first.open:
                continue
            base = candles[-size + 1:-1]
            if (all(bar.body <= min(first.body, last.body) / 2 for bar in base)
                    and max(bar.high for bar in base) - min(bar.low for bar in base) <= first.body
                    and last.close > max(bar.high for bar in base)):
                patterns.append(("塔形底" if bullish else "塔形顶", size))
                break
    return patterns


def _star_body_gap(setup: list[DailyBar], direction: int) -> bool:
    first, middle, last = setup
    if direction > 0:
        return max(middle.open, middle.close) < min(first.open, first.close, last.open, last.close)
    return min(middle.open, middle.close) > max(first.open, first.close, last.open, last.close)


def _crossed_levels(bars: list[DailyBar], closes: list[float], formed: int, range_days: int,
                    direction: int) -> tuple[str, ...]:
    previous_close, close = closes[-2:]

    def crossed(previous_level: float, level: float) -> bool:
        return (direction * (previous_close - previous_level) <= 0
                and direction * (close - level) > 0 and direction * (close - previous_close) > 0)

    platform, averages, fibonacci = [], [], []
    # Freeze historical price levels before the pattern completes, including for later confirmation.
    history = bars[max(0, formed - range_days):formed]
    if len(history) >= 10:
        base = history[-10:]
        low, high = min(bar.low for bar in base), max(bar.high for bar in base)
        if 0 < high - low <= low * 0.08:
            level = high if direction > 0 else low
            if crossed(level, level):
                platform.append(f"平台{'上沿' if direction > 0 else '下沿'} {level:.2f}")

    for period in IMPORTANT_MAS:
        if len(closes) > period:
            previous_ma = sum(closes[-period - 1:-1]) / period
            current_ma = sum(closes[-period:]) / period
            if crossed(previous_ma, current_ma):
                averages.append(f"MA{period} {current_ma:.2f}")

    if len(history) == range_days:
        low, high = min(bar.low for bar in history), max(bar.high for bar in history)
        if high > low:
            for ratio in FIBONACCI_RATIOS:
                level = low + ratio * (high - low) if direction > 0 else high - ratio * (high - low)
                if crossed(level, level):
                    fibonacci.append(f"黄金分割 {ratio:.1%} {level:.2f}")

    return tuple(platform + averages + fibonacci) if sum(map(bool, (platform, averages, fibonacci))) >= 2 else ()


def strategy_three(bars: list[DailyBar], range_days: int,
                   price_position: Callable[[list[float], int], tuple[float | None, str]],
                   *, frequency: str) -> ReversalResult:
    closes = [bar.close for bar in bars]
    streak = nine_turn_streak(closes) if frequency == "daily" else 0
    nine_turn = "达成上涨九转" if streak >= 9 else "达成下跌九转" if streak <= -9 else None
    latest = len(bars) - 1
    positions = {}
    signals = []
    for formed in range(latest, max(-1, latest - CONFIRMATION_BARS - 1), -1):
        for direction, stage in ((1, "底部"), (-1, "顶部")):
            levels = None
            for name, size in _patterns(bars[max(0, formed + 1 - range_days):formed + 1], direction):
                start = formed - size + 1
                percentiles = []
                for index in range(max(0, start - 1), formed + 1):
                    if index not in positions:
                        positions[index] = price_position(closes[:index + 1], range_days)
                    percentile, position = positions[index]
                    if percentile is not None and position == stage:
                        percentiles.append(percentile)
                if not percentiles:
                    continue
                setup = bars[start:formed + 1]
                later = closes[formed + 1:]
                if direction > 0 and any(close < min(bar.low for bar in setup) for close in later):
                    continue
                if direction < 0 and any(close > max(bar.high for bar in setup) for close in later):
                    continue
                if levels is None:
                    levels = _crossed_levels(bars, closes, formed, range_days, direction) if latest else ()
                if formed == latest or levels:
                    extremum = min(percentiles) if direction > 0 else max(percentiles)
                    body_gap = name in ("早晨之星", "黄昏之星") and _star_body_gap(setup, direction)
                    signals.append(ReversalSignal(name, direction, bars[formed].date, extremum, levels,
                                                  body_gap=body_gap))
    return ReversalResult(tuple(signals), nine_turn, gap_signals(bars, range_days, price_position))
