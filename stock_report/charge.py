"""A-share daily advance/decline breadth statistics."""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time
import logging
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from .calendar import resolve_target
from .csv_store import CsvStore
from .data import worker_pipe

logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
DATE = "交易日期"
COLUMNS = (DATE, "涨幅大于5%", "涨幅大于9.8%", "跌幅大于5%", "跌幅大于9.8%", "统计股票总数")
CHARGE_CSV = Path(__file__).resolve().parents[1] / "csv_data" / "charge.csv"
PREFIXES = ("60", "00", "300", "688")
SNAPSHOT_TIMEOUT = 90
SNAPSHOT_SOURCES = (
    ("东方财富", ("stock_zh_a_spot_em",)),
    ("新浪", ("stock_zh_a_spot_sina", "stock_zh_a_spot")),
    ("腾讯", ("stock_zh_a_spot_tx",)),
)


@dataclass(frozen=True)
class ChargeInfo:
    rows: tuple[tuple[date, int, int, int, int, int], ...] = ()


def read_charge(path: Path = CHARGE_CSV, *, target: date, limit: int = 10) -> ChargeInfo:
    try:
        frame = CsvStore(path, DATE, COLUMNS, float_digits=0).read()
    except (OSError, ValueError):
        return ChargeInfo()
    rows = []
    for _, row in frame.loc[frame[DATE] <= pd.Timestamp(target)].iterrows():
        try:
            counts = [float(row[column]) for column in COLUMNS[1:]]
        except (TypeError, ValueError):
            continue
        if not all(isfinite(count) and count >= 0 and count.is_integer() for count in counts):
            continue
        up5, up98, down5, down98, total = map(int, counts)
        if up98 <= up5 and down98 <= down5 and up5 + down5 <= total and total > 0:
            rows.append((row[DATE].date(), up5, up98, down5, down98, total))
    return ChargeInfo(tuple(rows[-limit:]) if limit > 0 else ())


def count_snapshot(frame: pd.DataFrame) -> dict[str, int]:
    required = {"代码", "名称", "涨跌幅"}
    if frame is None or frame.empty or not required.issubset(frame.columns):
        raise ValueError("A 股快照缺少代码、名称或涨跌幅字段")
    rows = frame.copy()
    codes = rows["代码"].astype(str).str.strip().str.zfill(6)
    names = rows["名称"].astype(str).str.strip().str.lower()
    change = pd.to_numeric(rows["涨跌幅"], errors="coerce")
    valid = (codes.str.startswith(PREFIXES) & change.notna() &
             ~names.str.contains("etf|st|reit|lof", regex=True, na=False))
    change = change.loc[valid]
    return {
        "涨幅大于5%": int((change > 5).sum()),
        "涨幅大于9.8%": int((change > 9.8).sum()),
        "跌幅大于5%": int((change < -5).sum()),
        "跌幅大于9.8%": int((change < -9.8).sum()),
        "统计股票总数": int(change.size),
    }


def sync_charge(frame: pd.DataFrame, day: date, *, path: Path = CHARGE_CSV) -> None:
    store = CsvStore(path, DATE, COLUMNS, float_digits=0)
    existing = store.read(repair=False)
    values = count_snapshot(frame)
    if values["统计股票总数"] == 0:
        raise ValueError("A 股快照没有可统计的股票")
    incoming = pd.DataFrame([{DATE: day, **values}])
    start = (pd.Timestamp(day) - pd.DateOffset(years=1)).date()
    store.sync(incoming, start=start, end=day, expected_dates=[day],
               derive=lambda data: data, existing=existing)


def _fetch_source(api, names: tuple[str, ...]) -> pd.DataFrame:
    for name in names:
        fetch = getattr(api, name, None)
        if callable(fetch):
            return fetch()
    raise AttributeError("当前 AkShare 版本没有对应的快照接口")


def _snapshot_worker(connection, names: tuple[str, ...]) -> None:
    try:
        import akshare as ak

        connection.send((True, _fetch_source(ak, names)))
    except Exception as exc:
        connection.send((False, type(exc).__name__))
    finally:
        connection.close()


def _request_snapshot(names: tuple[str, ...]) -> pd.DataFrame:
    with worker_pipe(_snapshot_worker, names) as reader:
        if not reader.poll(SNAPSHOT_TIMEOUT):
            raise TimeoutError(f"快照获取超过 {SNAPSHOT_TIMEOUT} 秒")
        try:
            ok, payload = reader.recv()
        except EOFError:
            raise RuntimeError("行情进程提前退出") from None
    if not ok:
        raise RuntimeError(f"接口返回 {payload}")
    return payload


def _normalize_snapshot(frame: pd.DataFrame, source: str) -> pd.DataFrame:
    if frame is None or frame.empty:
        raise ValueError("快照为空")
    if source == "腾讯":
        frame = frame.rename(columns={"code": "代码", "name": "名称", "zdf": "涨跌幅", "volume": "成交量"})
    else:
        frame = frame.copy()
    if not {"代码", "名称", "涨跌幅"}.issubset(frame.columns):
        raise ValueError("快照缺少代码、名称或涨跌幅字段")
    if source == "腾讯" and "成交量" not in frame:
        raise ValueError("腾讯快照缺少成交量字段")
    frame["代码"] = frame["代码"].astype(str).str.strip().str.replace(r"^(?:sh|sz|bj)", "", regex=True, case=False)
    frame = frame.drop_duplicates(subset="代码").copy()
    if source != "东方财富" and "成交量" in frame:
        frame.loc[~pd.to_numeric(frame["成交量"], errors="coerce").gt(0), "涨跌幅"] = None
    return frame


def fetch_snapshot(api=None) -> pd.DataFrame:
    failures = []
    for source, names in SNAPSHOT_SOURCES:
        try:
            frame = _fetch_source(api, names) if api is not None else _request_snapshot(names)
            frame = _normalize_snapshot(frame, source)
            if count_snapshot(frame)["统计股票总数"] == 0:
                raise ValueError("没有可统计的股票")
        except (RuntimeError, TimeoutError, ValueError) as exc:
            failures.append(f"{source}（{exc}）")
        except Exception as exc:
            failures.append(f"{source}（{type(exc).__name__}）")
        else:
            logger.info("使用%s A 股快照", source)
            return frame
        logger.warning("A 股快照不可用：%s", failures[-1])
    raise RuntimeError("全部 A 股快照来源失败：" + "、".join(failures))


def main() -> int:
    parser = argparse.ArgumentParser(description="A 股涨跌幅统计")
    parser.add_argument("command", choices=("update",))
    parser.add_argument("--scheduled", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = datetime.now(SHANGHAI)
    target = resolve_target(now, scheduled=args.scheduled)
    if target is None:
        logger.info("%s 非交易日或尚未收盘，跳过涨跌幅统计", now.date())
        return 0
    if target != now.date() or now.time() <= time(16):
        logger.warning("涨跌幅统计只在交易日北京时间 16:00 后采集当日快照，跳过 %s", target)
        return 0
    try:
        frame = fetch_snapshot()
        sync_charge(frame, target)
        logger.info("%s 已写入涨跌幅统计", target)
    except Exception:
        logger.exception("涨跌幅统计失败")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
