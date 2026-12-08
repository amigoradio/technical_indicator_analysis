"""Classify directional opening gaps against levels known before the gap."""

from collections.abc import Callable
from dataclasses import dataclass

from .models import DailyBar


GAP_CONFIRMATION_BARS = 3
RECENT_BREAKOUT_BARS = 3


@dataclass(frozen=True)
class PriceZone:
    near: float
    far: float


def _platform_edge(history: list[DailyBar], direction: int) -> float | None:
    if len(history) < 10:
        return None
    recent = history[-10:]
    low = min(bar.low for bar in recent)
    high = max(bar.high for bar in recent)
    if 0 < high - low <= 0.08 * low:
        return high if direction > 0 else -low
    return None


def _key_zones(history: list[DailyBar], direction: int) -> set[PriceZone]:
    """Use signed prices so upward and downward gaps share the same rules."""
    highs = [bar.high if direction > 0 else -bar.low for bar in history]
    lows = [bar.low if direction > 0 else -bar.high for bar in history]
    zones: set[PriceZone] = set()
    for size in (10, 20, 40, 60):
        if len(history) >= size:
            low, high = min(lows[-size:]), max(highs[-size:])
            if 0 < high - low <= 0.08 * abs(low if direction > 0 else high):
                zones.add(PriceZone(high, high))

    # A pivot only becomes available after two completed bars on each side.
    pivot_lows = []
    for i in range(max(2, len(history) - 60), len(history) - 2):
        neighbors = (i - 2, i - 1, i + 1, i + 2)
        if all(highs[i] > highs[j] for j in neighbors):
            zones.add(PriceZone(highs[i], highs[i]))
        if all(lows[i] < lows[j] for j in neighbors):
            pivot_lows.append(i)
    for first, second in zip(pivot_lows, pivot_lows[1:]):
        bottom, other = lows[first], lows[second]
        if second - first >= 4 and abs(bottom - other) <= 0.03 * min(abs(bottom), abs(other)):
            neckline = max(highs[first + 1:second])
            if neckline - max(bottom, other) >= 0.03 * abs(bottom):
                zones.add(PriceZone(neckline, neckline))

    closes = [direction * bar.close for bar in history]
    averages = sorted(sum(closes[-period:]) / period for period in (5, 10, 20, 60)
                      if len(closes) >= period)
    for near, far in zip(averages, averages[2:]):
        if far - near <= 0.02 * min(abs(near), abs(far)):
            zones.add(PriceZone(near, far))
    return zones


def _is_extended(closes: list[float], gap: int, direction: int) -> bool:
    history = closes[:gap]
    if len(history) < 20:
        return False
    last = history[-1]
    ten_bar_move = direction * (last / history[-11] - 1)
    first_five = direction * (history[-6] / history[-11] - 1)
    last_five = direction * (last / history[-6] - 1)
    ma20 = sum(history[-20:]) / 20
    return (ten_bar_move >= 0.08 and last_five > max(first_five, 0)
            and direction * (last / ma20 - 1) >= 0.05)


def gap_signals(bars: list[DailyBar], range_days: int,
                price_position: Callable[[list[float], int], tuple[float | None, str]]) -> tuple[str, ...]:
    """Report new gaps and the first confirmation of a reversal or failed break."""
    closes = [bar.close for bar in bars]
    latest = len(bars) - 1
    labels = []
    zones_by_bar: dict[tuple[int, int], set[PriceZone]] = {}

    def zones_at(index: int, direction: int) -> set[PriceZone]:
        key = (index, direction)
        if key not in zones_by_bar:
            zones_by_bar[key] = _key_zones(bars[max(0, index - 60):index], direction)
        return zones_by_bar[key]

    for index in range(latest, max(0, latest - GAP_CONFIRMATION_BARS - 1), -1):
        previous, bar = bars[index - 1:index + 1]
        if bar.open > previous.high:
            direction, edge, side = 1, previous.high, "向上"
        elif bar.open < previous.low:
            direction, edge, side = -1, -previous.low, "向下"
        else:
            continue
        opening, closing = direction * bar.open, direction * bar.close
        high = bar.high if direction > 0 else -bar.low
        zones = zones_at(index, direction)
        platform_edge = _platform_edge(bars[max(0, index - 10):index], direction)
        attempted = [zone for zone in zones if edge <= zone.far < opening
                     and (platform_edge is None or opening > platform_edge)]
        crossed = any(closing > zone.far for zone in attempted) and (platform_edge is None or closing > platform_edge)
        extended = _is_extended(closes, index, direction)
        stage = "顶部" if direction > 0 else "底部"
        late_trend = extended and any(price_position(closes[:end], range_days)[1] == stage
                                      for end in (index, index + 1))
        filled = False
        confirmation = None
        for offset, following in enumerate(bars[index:latest + 1]):
            retreat = following.low if direction > 0 else -following.high
            filled = filled or retreat <= edge
            close = direction * following.close
            if offset and filled and late_trend and close < opening:
                confirmation = (index + offset, side + "衰竭跳空")
            elif filled and any(close < zone.far for zone in attempted):
                confirmation = (index + offset, side + ("跳空假突破（诱多）" if direction > 0 else "跳空假跌破（诱空）"))
            if confirmation:
                break
        if confirmation:
            confirmed_at, label = confirmation
            if confirmed_at == latest:
                labels.append(label)
            continue
        if index != latest:
            continue
        if crossed:
            volume_history = bars[max(0, index - 20):index]
            average_volume = sum(item.volume for item in volume_history) / len(volume_history)
            strong_volume = (len(volume_history) == 20 and average_volume > 0
                             and bar.volume >= 1.5 * average_volume)
            label = "向上突破跳空" if direction > 0 else "向下跌破跳空"
            labels.append(label + ("[放量]" if strong_volume else ""))
        elif any(opening <= zone.far and high >= zone.near and closing < zone.near for zone in zones
                 if edge < zone.far):
            labels.append(side + ("跳空试探压力" if direction > 0 else "跳空试探支撑"))
        elif not extended:
            for breakout in range(index - 1, max(0, index - RECENT_BREAKOUT_BARS - 1), -1):
                before = direction * closes[breakout - 1]
                since = min(direction * price for price in closes[breakout:index + 1])
                prior_platform = _platform_edge(bars[max(0, breakout - 10):breakout], direction)
                if prior_platform is not None and min(since, edge) <= prior_platform:
                    continue
                if any(before <= zone.far < since and edge > zone.far for zone in zones_at(breakout, direction)):
                    labels.append(side + "中继跳空")
                    break
    return tuple(dict.fromkeys(labels))
