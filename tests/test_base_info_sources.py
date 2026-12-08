from datetime import date, datetime, timedelta
from http.client import RemoteDisconnected
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd
from requests.exceptions import ConnectionError, JSONDecodeError, ReadTimeout

from stock_report.calendar import _akshare_dates, _baostock_dates
from stock_report.charge import count_snapshot, fetch_snapshot
from stock_report.erp import BOND, DATE, ErpSource
from stock_report import charge, margin, pepb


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

    def test_charge_uses_tencent_after_sina_read_timeout(self):
        eastmoney = Mock(side_effect=ConnectionError)
        sina = Mock(side_effect=ReadTimeout)
        tencent = Mock(return_value=pd.DataFrame({
            "code": ["sh600001", "sz000002", "sz300003", "sz300003", "sh688004"],
            "name": ["普通股票", "停牌股票", "普通股票", "普通股票", "ST股票"],
            "zdf": ["6.1", "0", "-9.9", "-9.9", "10"],
            "volume": ["100", "0", "200", "200", "100"],
        }))
        api = SimpleNamespace(stock_zh_a_spot_em=eastmoney, stock_zh_a_spot_sina=sina, stock_zh_a_spot_tx=tencent)
        self.assertEqual(tuple(count_snapshot(fetch_snapshot(api)).values()), (1, 0, 1, 1, 2))
        for source in (eastmoney, sina, tencent):
            source.assert_called_once()

    def test_charge_snapshot_timeout_cancels_wait_before_trying_next_source(self):
        with patch.object(charge, "worker_pipe") as pipe:
            reader = pipe.return_value.__enter__.return_value
            reader.poll.return_value = False
            with self.assertRaises(TimeoutError):
                charge._request_snapshot(("stock_zh_a_spot_sina",))
            reader.poll.assert_called_once_with(charge.SNAPSHOT_TIMEOUT)
            reader.recv.assert_not_called()
            pipe.return_value.__exit__.assert_called_once()

    def test_charge_does_not_write_when_all_snapshots_fail(self):
        now = datetime(2026, 11, 30, 17, tzinfo=charge.SHANGHAI)
        with (patch.object(charge, "datetime") as clock,
              patch.object(charge, "resolve_target", return_value=DAY),
              patch.object(charge, "_request_snapshot", side_effect=TimeoutError) as request,
              patch.object(charge, "sync_charge") as sync,
              patch("sys.argv", ["charge", "update"]), self.assertLogs(charge.logger, level="WARNING")):
            clock.now.return_value = now
            self.assertEqual(charge.main(), 1)
            self.assertEqual(request.call_count, 3)
            sync.assert_not_called()

    def test_charge_does_not_assign_a_live_snapshot_to_an_older_session(self):
        now = datetime(2026, 12, 1, 10, tzinfo=charge.SHANGHAI)
        with (patch.object(charge, "datetime") as clock,
              patch.object(charge, "resolve_target", return_value=DAY),
              patch.object(charge, "fetch_snapshot") as fetch,
              patch("sys.argv", ["charge", "update"])):
            clock.now.return_value = now
            self.assertEqual(charge.main(), 0)
            fetch.assert_not_called()

    def test_margin_continues_after_disconnect_and_saves_only_confirmed_rows(self):
        days = [date(2026, 11, 26), date(2026, 11, 27), DAY]
        now = datetime(2026, 11, 30, 17, tzinfo=margin.SHANGHAI)
        with TemporaryDirectory() as folder, patch.object(margin, "resolve_target", return_value=DAY):
            path = Path(folder) / "margin.csv"
            store = margin.CsvStore(path, margin.DATE, margin.COLUMNS)
            store._write(pd.DataFrame([
                {margin.DATE: days[0], margin.BALANCE: 190},
                {margin.DATE: days[1], margin.BALANCE: 240},
            ]).reindex(columns=margin.COLUMNS))
            source = Mock(spec=margin.MarginSource, api=object())
            source.sessions.return_value = days
            source.shanghai.return_value = dict.fromkeys(days, 100)
            disconnect = ConnectionError(RemoteDisconnected("connection closed"))
            source.shenzhen.side_effect = [110, disconnect, 130]
            with self.assertLogs(margin.logger, level="WARNING"):
                margin.sync_margin(source, now, path=path, scheduled=True)
            self.assertEqual(store.read()[margin.BALANCE].tolist(), [210, 240, 230])
            self.assertEqual([args.args[0] for args in source.shenzhen.call_args_list], days)

            saved = path.read_bytes()
            for repair, error in ((False, disconnect), (False, ValueError("invalid schema")),
                                  (True, disconnect)):
                with self.subTest(repair=repair, error=type(error).__name__):
                    source.shenzhen.side_effect = error
                    if not repair:
                        with self.assertLogs(margin.logger, level="WARNING"):
                            margin.sync_margin(source, now, path=path)
                    else:
                        with self.assertRaises(type(error)):
                            margin.sync_margin(source, now, path=path, repair=repair)
                    self.assertEqual(path.read_bytes(), saved)

    def test_margin_keeps_csv_when_exchange_returns_non_json(self):
        now = datetime(2026, 11, 30, 17, tzinfo=margin.SHANGHAI)
        for failing_api in ("stock_margin_sse", "stock_margin_szse"):
            with self.subTest(failing_api=failing_api), TemporaryDirectory() as folder:
                path = Path(folder) / "margin.csv"
                store = margin.CsvStore(path, margin.DATE, margin.COLUMNS)
                store._write(pd.DataFrame([{margin.DATE: DAY, margin.BALANCE: 190}])
                             .reindex(columns=margin.COLUMNS))
                saved = path.read_bytes()
                api = SimpleNamespace(
                    stock_margin_sse=Mock(return_value=pd.DataFrame({
                        margin.DATE: [DAY], "融资余额": [100 * 1e8],
                    })),
                    stock_margin_szse=Mock(),
                )
                getattr(api, failing_api).side_effect = JSONDecodeError("Expecting value", "<html>", 0)
                source = margin.MarginSource(api)
                with (patch.object(source, "sessions", return_value=[DAY]),
                      patch.object(margin, "resolve_target", return_value=DAY),
                      patch.object(margin, "sleep")):
                    with self.assertLogs(margin.logger, level="WARNING"):
                        margin.sync_margin(source, now, path=path, scheduled=True)
                    getattr(api, failing_api).assert_called_once()
                    if failing_api == "stock_margin_sse":
                        api.stock_margin_szse.assert_not_called()
                    self.assertEqual(path.read_bytes(), saved)
                    with self.assertRaises(JSONDecodeError):
                        margin.sync_margin(source, now, path=path, repair=True)
                    self.assertEqual(path.read_bytes(), saved)

    def test_cni_uses_sina_to_date_official_valuation_after_disconnect(self):
        code = "399303"
        for close, matches in ((8311.422, True), (8311.50, False)):
            with self.subTest(close=close):
                latest = DAY - timedelta(days=3)
                sina = Mock(return_value=pd.DataFrame({
                    "date": [latest, DAY + timedelta(days=1), latest - timedelta(days=1)],
                    "close": [close, 8311.422, 8311.422],
                }))
                source = pepb.IndexSource(SimpleNamespace(stock_zh_index_daily=sina), interval=0)
                self.addCleanup(source.session.close)
                source.json = Mock(side_effect=[
                    {"data": {"rows": [{
                        "indexcode": code, "closeingPoint": 8311.422, "peDynamic": 28.0521, "pb": 2.04,
                    }]}},
                    ConnectionError(RemoteDisconnected("connection closed")),
                ])
                with self.assertLogs(pepb.logger, level="WARNING"):
                    frame = source.cni(code, DAY - timedelta(days=19), DAY)
                sina.assert_called_once_with(symbol="sz399303")
                if matches:
                    self.assertEqual(frame.iloc[0][pepb.DAY], pd.Timestamp(latest))
                    self.assertEqual(frame.iloc[0][pepb.PE], 28.0521)
                    self.assertEqual(frame.iloc[0][pepb.PB], 2.04)
                else:
                    self.assertTrue(frame.empty)

    def test_pepb_saves_completed_batch_before_later_index_is_interrupted(self):
        indexes = pd.DataFrame({pepb.CODE: ["000001", "000002", "000003"],
                                pepb.NAME: ["甲", "乙", "丙"], "市场": ["1", "1", "1"]})
        sample = pd.DataFrame({pepb.DAY: [DAY], pepb.PE: [10], pepb.PB: [1], pepb.DIVIDEND: [2]})
        source = Mock()
        source.csindex.side_effect = [ReadTimeout(), sample, KeyboardInterrupt()]
        with (TemporaryDirectory() as folder,
              patch.object(pepb, "resolve_target", return_value=DAY),
              patch.object(pepb, "_read", return_value=indexes),
              patch.object(pepb, "IndexSource", return_value=source),
              patch.object(pepb, "CHECKPOINT_SIZE", 1),
              patch.dict("sys.modules", {"akshare": SimpleNamespace()})):
            output = Path(folder) / "pepb.csv"
            with patch("sys.argv", ["pepb", "update", "--output", str(output)]):
                with self.assertRaises(KeyboardInterrupt):
                    pepb.main()
            saved = pd.read_csv(output, dtype={pepb.CODE: str})
            self.assertEqual(saved[pepb.CODE].tolist(), ["000002"])
            source.session.close.assert_called_once()
