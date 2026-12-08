from datetime import date
import logging

from ..models import DailyBar, Stock, validate_bars

logger = logging.getLogger(__name__)


def get_name(stock: Stock) -> str:
    """Optional metadata lookup, bounded separately from historical prices."""
    import akshare as ak

    if stock.market == "HK":
        frame = ak.stock_hk_spot_em()
    elif stock.is_etf:
        frame = ak.fund_etf_spot_em()
    else:
        frame = ak.stock_info_a_code_name()
    code = stock.code[2:] if stock.market == "HK" else stock.code
    for row in frame.to_dict("records"):
        row_code = str(row.get("代码", row.get("code", ""))).strip()
        if row_code.zfill(len(code)) == code:
            return str(row.get("名称", row.get("name", ""))).strip()
    return ""


def fetch(stock: Stock, start: date, end: date, *, frequency: str = "daily") -> list[DailyBar]:
    import akshare as ak

    kwargs = dict(period=frequency, start_date=start.strftime("%Y%m%d"),
                  end_date=end.strftime("%Y%m%d"), adjust=stock.adjustment)
    if stock.market == "HK":
        symbol = stock.code[2:]
        try:
            eastmoney = getattr(ak, "stock_hk_hist_em", None) or ak.stock_hk_hist
            bars = _to_bars(eastmoney(symbol=symbol, **kwargs), stock)
            return validate_bars(bars, end, allow_previous=True)
        except Exception as exc:
            if frequency != "daily":
                raise
            logger.warning("港股 %s 东方财富历史行情不可用（%s），尝试新浪",
                           stock.code, type(exc).__name__)
        sina = getattr(ak, "stock_hk_hist_sina", None) or ak.stock_hk_daily
        frame = sina(symbol=symbol, adjust=stock.adjustment)
        bars = [bar for bar in _to_bars(frame, stock) if start <= bar.date <= end]
        return validate_bars(bars, end, allow_previous=True)
    elif stock.is_etf:
        # fund_etf_hist_em is required for ETFs; stock_zh_a_hist is the
        # ordinary-share endpoint and returns empty data for some ETFs.
        frame = ak.fund_etf_hist_em(symbol=stock.code, **kwargs)
        return validate_bars(_to_bars(frame, stock), end, allow_previous=frequency == "weekly")
    else:
        api = ak.stock_zh_a_hist
        kwargs["symbol"] = stock.code
    frame = api(**kwargs)
    return _to_bars(frame, stock)


def _to_bars(frame, stock: Stock) -> list[DailyBar]:
    if frame is None or frame.empty:
        return []
    # Eastmoney A-share history reports lots (100 shares); HK history reports shares.
    volume_scale = 1 if stock.market == "HK" else 100
    rows = frame.to_dict("records")
    bars = []
    for row in rows:
        date_value = row.get("日期", row.get("date"))
        amount = row.get("成交额", row.get("amount"))
        name = row.get("名称", row.get("name"))
        bars.append(DailyBar(date.fromisoformat(str(date_value)[:10]),
                             *(float(row.get(key, row.get(key_en)))
                               for key, key_en in (("开盘", "open"), ("最高", "high"),
                                                   ("最低", "low"), ("收盘", "close"))),
                             float(row.get("成交量", row.get("volume", 0))) * volume_scale,
                             float(amount) if amount not in (None, "") else None,
                             str(name).strip() if name not in (None, "") else None))
    return bars
