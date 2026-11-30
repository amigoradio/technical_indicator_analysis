"""ETF creation/redemption flow used by the daily report."""

from dataclasses import dataclass
from datetime import date, timedelta
import logging
from pathlib import Path
import time

import pandas as pd

from .calendar import trading_calendar

logger = logging.getLogger(__name__)
ETF_FILE = Path(__file__).resolve().parents[1] / "csv_data" / "etf.csv"
TYPES = ("hs300", "sz50", "500", "1000", "chyb", "k50", "sz180")
NAMES = {"hs300": "\u6caa\u6df1300ETF", "sz50": "\u4e0a\u8bc150ETF", "500": "\u4e2d\u8bc1500ETF",
         "1000": "\u4e2d\u8bc11000ETF", "chyb": "\u521b\u4e1a\u677fETF", "k50": "\u79d1\u521b50ETF",
         "sz180": "\u4e0a\u8bc180ETF"}


@dataclass(frozen=True)
class EtfFlowInfo:
    total: float
    by_type: tuple[tuple[str, float], ...]
    label: str


def _column(frame: pd.DataFrame, candidates: tuple[str, ...]) -> str:
    for column in frame.columns:
        if any(candidate in str(column) for candidate in candidates):
            return column
    raise ValueError(f"ETF 接口缺少字段：{candidates}")


def _scale_rows(frame: pd.DataFrame, day: date) -> dict[str, float]:
    if frame is None or frame.empty:
        return {}
    code_col = _column(frame, ("\u57fa\u91d1\u4ee3\u7801", "\u8bc1\u5238\u4ee3\u7801"))
    share_col = _column(frame, ("\u57fa\u91d1\u4efd\u989d", "\u603b\u4efd\u989d"))
    date_col = _column(frame, ("\u7edf\u8ba1\u65e5\u671f", "\u65e5\u671f"))
    data = frame.copy()
    data["_code"] = data[code_col].astype(str).str.extract(r"(\d{6})", expand=False)
    data["_date"] = pd.to_datetime(data[date_col], errors="coerce").dt.date
    data["_shares"] = pd.to_numeric(data[share_col], errors="coerce")
    return {str(row["_code"]): float(row["_shares"])
            for _, row in data.iterrows()
            if row["_date"] == day and pd.notna(row["_shares"])}


def _nav_rows(frame: pd.DataFrame, days: tuple[date, ...]) -> dict[tuple[str, date], float]:
    if frame is None or frame.empty:
        return {}
    code_col = _column(frame, ("\u57fa\u91d1\u4ee3\u7801", "\u8bc1\u5238\u4ee3\u7801"))
    result = {}
    codes = frame[code_col].astype(str).str.extract(r"(\d{6})", expand=False)
    for column in frame.columns:
        text = str(column)
        for day in days:
            if text.startswith(day.isoformat()) and "\u5355\u4f4d\u51c0\u503c" in text:
                values = pd.to_numeric(frame[column], errors="coerce")
                result.update({(code, day): float(value) for code, value in zip(codes, values)
                               if pd.notna(value)})
    return result


def _historical_nav(api, codes: set[str], start: date, end: date,
                    interval: float) -> dict[tuple[str, date], float]:
    result = {}
    for code in codes:
        try:
            frame = api.fund_etf_fund_info_em(
                fund=code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d")
            )
            if frame is None or frame.empty:
                continue
            date_col = _column(frame, ("净值日期", "日期"))
            nav_col = _column(frame, ("单位净值",))
            dates = pd.to_datetime(frame[date_col], errors="coerce").dt.date
            values = pd.to_numeric(frame[nav_col], errors="coerce")
            result.update({(code, day): float(value) for day, value in zip(dates, values)
                           if pd.notna(day) and start <= day <= end and pd.notna(value)})
        except Exception:
            logger.warning("ETF %s 单位净值查询失败", code)
        time.sleep(max(0.0, interval))
    return result


def _label(total: float, previous_average: float) -> str | None:
    if total > 300 and previous_average > 0 and total >= 2 * previous_average:
        return "国家队大幅加仓" if total > 500 else "国家队加仓"
    if total < -300 and previous_average < 0 and abs(total) >= 2 * abs(previous_average):
        return "国家队大幅减仓" if total < -500 else "国家队减仓"
    return None


def collect_etf_flow(target: date, *, path: Path = ETF_FILE, api=None,
                     interval: float = 1.0) -> EtfFlowInfo | None:
    """Fetch two sessions of exchange scale and current/prior unit NAV."""
    config = pd.read_csv(path, encoding="utf-8-sig", dtype={"代码": str})
    config["代码"] = config["代码"].str.zfill(6)
    sessions = trading_calendar(target - timedelta(days=15), target)
    days = [row.calendar_date for row in sessions.itertuples()
            if int(row.is_trading_day) == 1 and row.calendar_date <= target]
    if len(days) < 12:
        return None
    days = days[-12:]
    current = days[-1]
    api = api
    if api is None:
        import akshare as api
    scale = {}
    for market, function in ((1, api.fund_etf_scale_sse), (2, api.fund_scale_daily_szse)):
        codes = set(config.loc[config["市场"] == market, "代码"])
        for day in days:
            try:
                if market == 1:
                    frame = function(date=day.strftime("%Y%m%d"))
                else:
                    frame = function(start_date=day.strftime("%Y%m%d"),
                                     end_date=day.strftime("%Y%m%d"), symbol="ETF")
                scale.update({(code, day): shares for code, shares in _scale_rows(frame, day).items()
                              if code in codes})
            except Exception:
                logger.warning("ETF %s 规模查询失败：%s", day, type(function).__name__)
            time.sleep(max(0.0, interval))
    codes = set(config["代码"])
    nav = _historical_nav(api, codes, days[0], current, interval)
    daily_totals = []
    latest_by_type = {kind: 0.0 for kind in TYPES}
    for day_index in range(1, len(days)):
        day, previous = days[day_index], days[day_index - 1]
        totals = {kind: 0.0 for kind in TYPES}
        for row in config.itertuples(index=False):
            today_shares = scale.get((row.代码, day))
            old_shares = scale.get((row.代码, previous))
            unit_nav = nav.get((row.代码, day))
            if today_shares is not None and old_shares is not None and unit_nav is not None:
                totals[row.类型] += (today_shares - old_shares) * unit_nav / 1e8
        daily_totals.append(sum(totals.values()))
        if day == current:
            latest_by_type = totals
    if len(daily_totals) < 11:
        return None
    total = daily_totals[-1]
    average = sum(daily_totals[:-1]) / 10
    label = _label(total, average)
    if label is None:
        return None
    return EtfFlowInfo(total, tuple((NAMES[kind], round(latest_by_type[kind], 2)) for kind in TYPES), label)
