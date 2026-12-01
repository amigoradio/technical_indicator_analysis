from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd
from requests.exceptions import ConnectionError

from stock_report.calendar import _akshare_dates, _baostock_dates
from stock_report.charge import count_snapshot, fetch_snapshot
from stock_report.erp import BOND, DATE, ErpSource


DAY = date(2026, 11, 30)


class BaseInfoSourceTests(unittest.TestCase):
    def test_calendar_supports_both_akshare_names(self):
        for name in ("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina"):
            with self.subTest(name=name):
                fetch = Mock(return_value=pd.DataFrame({"trade_date": [DAY]}))
                frame = _akshare_dates(SimpleNamespace(**{name: fetch}), DAY, DAY)
                self.assertEqual(frame.to_dict("records"), [{"calendar_date": DAY, "is_trading_day": 1}])

    def test_baostock_calendar_reads_rows_across_pages(self):
        result = Mock(error_code="0", fields=["calendar_date", "is_trading_day"])
        result.next.side_effect = [True, True, False]
        result.get_row_data.side_effect = [["2026-11-29", "0"], ["2026-11-30", "1"]]
        sdk = Mock()
        sdk.login.return_value.error_code = "0"
        sdk.query_trade_dates.return_value = result
        with patch.dict("sys.modules", {"baostock": sdk}):
            frame = _baostock_dates(date(2026, 11, 29), DAY)
        self.assertEqual(frame["is_trading_day"].tolist(), [0, 1])
        result.get_data.assert_not_called()
        sdk.logout.assert_called_once()

    def test_erp_reads_named_ten_year_yield_from_both_akshare_names(self):
        for name in ("bond_zh_us_yield_em", "bond_zh_us_rate"):
            with self.subTest(name=name):
                fetch = Mock(return_value=pd.DataFrame({
                    "中国国债收益率10年": [1.6], "美国国债收益率10年": [4.1], "日期": [DAY],
                }))
                source = ErpSource(SimpleNamespace(**{name: fetch}), request_interval=0)
                self.assertEqual(source.bond(DAY).to_dict("records"), [{DATE: DAY, BOND: 1.6}])
                fetch.assert_called_once_with(start_date="20261130")

    def test_charge_switches_to_sina_and_filters_suspended_stocks(self):
        for name in ("stock_zh_a_spot_sina", "stock_zh_a_spot"):
            with self.subTest(name=name):
                eastmoney = Mock(side_effect=ConnectionError)
                sina = Mock(return_value=pd.DataFrame({
                    "代码": ["sh600001", "sz000002", "sz300003", "sh688004", "bj830001"],
                    "名称": ["普通股票", "停牌股票", "普通股票", "ST股票", "北交所股票"],
                    "涨跌幅": [6, 0, -10, 10, 10],
                    "成交量": [100, 0, 100, 100, 100],
                }))
                api = SimpleNamespace(stock_zh_a_spot_em=eastmoney, **{name: sina})
                counts = count_snapshot(fetch_snapshot(api))
                self.assertEqual(counts["统计股票总数"], 2)
                self.assertEqual(counts["涨幅大于5%"], 1)
                self.assertEqual(counts["跌幅大于9.8%"], 1)
                eastmoney.assert_called_once()
                sina.assert_called_once()
