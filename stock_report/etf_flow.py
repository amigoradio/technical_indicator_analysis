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


def _nav_rows(frame: pd.DataFrame, days: tuple[date, date]) -> dict[tuple[str, date], float]:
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


def collect_etf_flow(target: date, *, path: Path = ETF_FILE, api=None,
                     interval: float = 1.0) -> EtfFlowInfo | None:
    """Fetch two sessions of exchange scale and current/prior unit NAV."""
    config = pd.read_csv(path, encoding="utf-8-sig", dtype={"代码": str})
    config["代码"] = config["代码"].str.zfill(6)
    sessions = trading_calendar(target - timedelta(days=15), target)
    days = [row.calendar_date for row in sessions.itertuples()
            if int(row.is_trading_day) == 1 and row.calendar_date <= target]
    if len(days) < 2:
        return None
    previous, current = days[-2], days[-1]
    api = api
    if api is None:
        import akshare as api
    scale = {}
    for market, function in ((1, api.fund_etf_scale_sse), (2, api.fund_scale_daily_szse)):
        codes = set(config.loc[config["市场"] == market, "代码"])
        for day in (previous, current):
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
    nav = _nav_rows(api.fund_etf_fund_daily_em(), (previous, current))
    rows = []
    for row in config.itertuples(index=False):
        today_shares, old_shares = scale.get((row.代码, current)), scale.get((row.代码, previous))
        unit_nav = nav.get((row.代码, current))
        if today_shares is None or old_shares is None or unit_nav is None:
            continue
        rows.append((row.类型, (today_shares - old_shares) * unit_nav / 1e8))
    if not rows:
        return None
    totals = {kind: sum(value for item, value in rows if item == kind) for kind in TYPES}
    total = sum(totals.values())
    if abs(total) <= 300:
        return None
    if total > 500:
        label = "国家队大幅加仓"
    elif total > 300:
        label = "国家队加仓"
    elif total < -500:
        label = "国家队大幅减仓"
    else:
        label = "国家队减仓"
    return EtfFlowInfo(total, tuple((NAMES[kind], round(totals[kind], 2)) for kind in TYPES), label)
