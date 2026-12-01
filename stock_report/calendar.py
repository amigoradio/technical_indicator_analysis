"""A-share trading-calendar lookup with an AkShare/BaoStock fallback."""

from datetime import date, datetime, time, timedelta
import logging
import os
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)


def _akshare_dates(api: Any, start: date, end: date) -> pd.DataFrame:
    fetch = getattr(api, "calendar_trade_date_hist_sina", None)
    if fetch is None:
        fetch = api.tool_trade_date_hist_sina
    frame = fetch()
    if frame is None or frame.empty or "trade_date" not in frame:
        raise ValueError("AkShare 交易日历为空")
    days = pd.to_datetime(frame["trade_date"], errors="coerce").dt.date
    days = [day for day in days if pd.notna(day) and start <= day <= end]
    return pd.DataFrame({"calendar_date": days, "is_trading_day": 1})


def _baostock_dates(start: date, end: date) -> pd.DataFrame:
    import baostock as bs

    login = bs.login()
    if getattr(login, "error_code", "0") != "0":
        raise RuntimeError("BaoStock 登录失败")
    try:
        result = bs.query_trade_dates(start_date=start.isoformat(), end_date=end.isoformat())
        if getattr(result, "error_code", "0") != "0":
            raise RuntimeError("BaoStock 交易日历查询失败")
        rows = []
        while result.error_code == "0" and result.next():
            rows.append(result.get_row_data())
        if result.error_code != "0":
            raise RuntimeError("BaoStock 交易日历分页读取失败")
        frame = pd.DataFrame(rows, columns=result.fields)
        if frame is None or frame.empty:
            raise ValueError("BaoStock 交易日历为空")
        frame["calendar_date"] = pd.to_datetime(frame["calendar_date"], errors="coerce").dt.date
        frame["is_trading_day"] = pd.to_numeric(frame["is_trading_day"], errors="coerce").fillna(0).astype(int)
        return frame[["calendar_date", "is_trading_day"]]
    finally:
        bs.logout()


def trading_calendar(
    start: date,
    end: date,
    *,
    akshare_api: Any | None = None,
) -> pd.DataFrame:
    """Return calendar rows including holidays, preferring AkShare and falling back to BaoStock."""
    if start > end:
        raise ValueError("交易日历开始日期不能晚于结束日期")
    try:
        import akshare as ak
        frame = _akshare_dates(akshare_api or ak, start, end)
        logger.info("使用 AkShare 获取交易日历")
        return frame.sort_values("calendar_date", ignore_index=True)
    except Exception as exc:
        logger.warning("AkShare 交易日历不可用（%s），切换 BaoStock", type(exc).__name__)
        return _baostock_dates(start, end).sort_values("calendar_date", ignore_index=True)


def is_trading_day(day: date, *, akshare_api: Any | None = None) -> bool:
    """Check an individual date, including exchange holidays."""
    frame = trading_calendar(day, day, akshare_api=akshare_api)
    return bool(not frame.empty and int(frame.iloc[0]["is_trading_day"]) == 1)


def resolve_target(
    now,
    *,
    scheduled: bool = False,
    weekly: bool = False,
    close_hour: int = 16,
    akshare_api: Any | None = None,
) -> date | None:
    """Resolve the report session for scheduled or manually triggered Actions."""
    planned = os.getenv("SCHEDULED_FOR") if scheduled else None
    if planned:
        scheduled_at = datetime.fromisoformat(planned)
        if scheduled_at.utcoffset() is None:
            raise ValueError("SCHEDULED_FOR 必须包含时区")
        now = scheduled_at.astimezone(ZoneInfo("Asia/Shanghai"))
    today = now.date()
    if scheduled and weekly:
        # weekly-close is scheduled for Friday. A delayed run still targets
        # the week of the most recent Friday, even if it starts next week.
        friday = today - timedelta(days=(today.weekday() - 4) % 7)
        monday = friday - timedelta(days=4)
        calendar = trading_calendar(monday, friday, akshare_api=akshare_api)
        sessions = calendar.loc[calendar["is_trading_day"] == 1, "calendar_date"]
        return max(sessions, default=None)

    calendar = trading_calendar(today - timedelta(days=31), today, akshare_api=akshare_api)
    trading = [row.calendar_date for row in calendar.itertuples()
               if int(row.is_trading_day) == 1 and row.calendar_date <= today]
    if scheduled and today not in trading:
        return None
    local_time = now.replace(tzinfo=None).time()
    # The morning cron uses the previous session, even if the runner starts after close.
    # Scheduled callers without cron metadata retain their date-only behavior.
    if today in trading and ((scheduled and not planned) or local_time > time(close_hour)):
        return today
    previous = [day for day in trading if day < today]
    return previous[-1] if previous else None
