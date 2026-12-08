"""Backfill a single session of base-info CSVs from dated market data."""

import argparse
import csv
from datetime import date, timedelta
from io import StringIO
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd

from . import charge, erp, margin, pepb


def insert_rows(path, rows, keys, *, replace_keys=()):
    original = path.read_bytes()
    lines = original.decode("utf-8-sig").splitlines(keepends=True)
    header = next(csv.reader(lines[:1]))
    key_indices = [header.index(key) for key in keys]

    def key(line):
        fields = next(csv.reader([line]))
        return tuple(fields[i] for i in key_indices)

    current = {key(line): line for line in lines[1:]}
    if len(current) != len(lines) - 1:
        raise ValueError(f"{path.name} 存在重复键")
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    incoming = rows[header].to_csv(index=False, header=False, date_format="%Y-%m-%d",
                                  lineterminator=newline).splitlines(keepends=True)
    previous = len(current)
    updated = 0
    for line in incoming:
        row_key = key(line)
        if row_key in replace_keys and row_key in current and current[row_key] != line:
            current[row_key] = line
            updated += 1
        else:
            current.setdefault(row_key, line)
    added = len(current) - previous
    if added or updated:
        content = (lines[0] + "".join(current[item] for item in sorted(current))).encode("utf-8-sig")
        if not original.startswith(b"\xef\xbb\xbf"):
            content = content[3:]
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
            try:
                handle.write(content)
                handle.close()
                if path.read_bytes() != original:
                    raise RuntimeError(f"{path.name} 已被其他进程更新")
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)
    print(f"{path.name}: added={added}, updated={updated}", flush=True)


def backfill_charge(day):
    import baostock as bs

    def read(result):
        rows = []
        while result.error_code == "0" and result.next():
            rows.append(result.get_row_data())
        if result.error_code != "0" or not rows:
            raise RuntimeError(f"BaoStock {result.error_code}: {result.error_msg}")
        return pd.DataFrame(rows, columns=result.fields)

    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError(login.error_msg)
    try:
        prices = read(bs.query_daily_history_k_AStock(day.isoformat()))
        stocks = read(bs.query_all_stock(day.isoformat()))
    finally:
        bs.logout()
    if not prices["date"].eq(day.isoformat()).all() or not prices["adjustflag"].eq("3").all():
        raise ValueError("BaoStock 未返回目标日期的不复权数据")
    stock_pattern = r"(?:sh\.(?:60\d{4}|688\d{3})|sz\.(?:00\d{4}|300\d{3}))"
    eligible = prices["code"].str.fullmatch(stock_pattern)
    traded = prices.loc[eligible & prices["tradestatus"].eq("1") & prices["isST"].eq("0")
                        & pd.to_numeric(prices["volume"], errors="coerce").gt(0)]
    listed = stocks.loc[stocks["code"].str.fullmatch(stock_pattern)
                        & stocks["tradeStatus"].eq("1")]
    coverage = listed["code"].isin(prices["code"]).mean()
    if len(listed) < 1000 or coverage < 0.98:
        raise ValueError(f"BaoStock 行情覆盖率不足 {coverage:.1%}")
    frame = traded.merge(stocks[["code", "code_name"]], on="code", validate="one_to_one")
    if len(frame) != len(traded) or pd.to_numeric(frame["pctChg"], errors="coerce").isna().any():
        raise ValueError("交易股票缺少名称或涨跌幅")
    frame["code"] = frame["code"].str.split(".").str[-1]
    counts = charge.count_snapshot(frame.rename(columns={"code": "代码", "code_name": "名称", "pctChg": "涨跌幅"}))
    print(f"BaoStock {day}: coverage={coverage:.1%} {tuple(counts.values())}", flush=True)
    insert_rows(charge.CHARGE_CSV, pd.DataFrame([{charge.DATE: day, **counts}]), [charge.DATE])


def backfill_erp(day, api):
    source = erp.ErpSource(api, request_interval=0)
    incoming = erp._merge(source.recent_pe(day, day), source.bond(day - timedelta(days=7)))
    if len(incoming) != 1 or incoming[erp.DATE].iloc[0] != day:
        raise ValueError("缺少指定日期的估值或利率")
    store = erp.CsvStore(erp.ERP_CSV, erp.DATE, erp.COLUMNS, float_digits=2)
    history = store.read()
    incoming[erp.DATE] = pd.to_datetime(incoming[erp.DATE])
    derived = erp._calculate(pd.concat([history, incoming], ignore_index=True))
    row = derived.loc[derived[erp.DATE].eq(pd.Timestamp(day))].round(dict.fromkeys(erp.COLUMNS[1:], 2))
    insert_rows(store.path, row, [erp.DATE])


def backfill_margin(day, api):
    source = margin.MarginSource(api)
    sessions = source.sessions(day)
    if day not in sessions or len(sessions) < 2:
        raise ValueError("交易日历中缺少指定日期")
    previous = sessions[sessions.index(day) - 1]
    store = margin.CsvStore(margin.MARGIN_CSV, margin.DATE, margin.COLUMNS)
    history = store.read()
    dates = [value for value in (previous, day) if pd.Timestamp(value) not in set(history[margin.DATE])]
    if not dates:
        return
    sse = source.shanghai(dates[0], dates[-1])
    incoming = pd.DataFrame([{margin.DATE: pd.Timestamp(value), margin.BALANCE: sse[value] + source.shenzhen(value)}
                             for value in dates])
    combined = pd.concat([history, incoming], ignore_index=True).sort_values(margin.DATE).reset_index(drop=True)
    derived = margin._derive(combined, sessions)
    row = derived.loc[derived[margin.DATE].eq(pd.Timestamp(day))].round(dict.fromkeys(margin.COLUMNS[1:], 8))
    insert_rows(store.path, row, [margin.DATE])


def backfill_pepb(day, api):
    indexes = pepb._read(pepb.INDEX_FILE, [pepb.CODE, pepb.NAME, "市场"]).drop_duplicates(pepb.CODE)
    history = pepb._read(pepb.VALUATION_FILE, pepb.COLUMNS)
    target_rows = history.loc[history[pepb.DAY].eq(day.isoformat())].set_index(pepb.CODE)
    source = pepb.IndexSource(api, interval=1.5)
    incoming = []
    missing = []
    replacements = set()
    try:
        for code, name, market in indexes.itertuples(index=False, name=None):
            if code in target_rows.index and (pd.notna(target_rows.loc[code, pepb.PE]) or market == "3"):
                continue
            try:
                if code in target_rows.index:
                    stamp = day.strftime("%Y%m%d")
                    payload = source.json(erp.CSINDEX_PERF_URL, indexCode=code, startDate=stamp, endDate=stamp)
                    value, = [item["peg"] for item in payload.get("data", [])
                              if str(item["indexCode"]).zfill(6) == code and str(item["tradeDate"]) == stamp]
                    row = target_rows.loc[code].copy()
                    row[pepb.PE] = str(value)
                    frame = row.to_frame().T
                else:
                    fetch = source.cni if market == "3" else source.csindex
                    frame = fetch(code, day, day)
                frame[pepb.DAY] = pepb.parse_dates(frame[pepb.DAY])
                frame = frame.loc[frame[pepb.DAY].eq(pd.Timestamp(day))].copy()
                for metric in pepb.METRICS:
                    frame[metric] = pd.to_numeric(frame[metric], errors="coerce").replace([float("inf"), -float("inf")], float("nan"))
                frame = frame.dropna(subset=pepb.METRICS, how="all")
                if frame.empty:
                    raise ValueError("无目标日期数据")
                incoming.append(frame.fillna({pepb.DIVIDEND: 0, pepb.PB: 0}).assign(**{pepb.CODE: code, pepb.NAME: name}))
                if code in target_rows.index and frame[pepb.PE].notna().any():
                    replacements.add((code, day.isoformat()))
                if not frame[pepb.PE].notna().any():
                    missing.append(code)
                print(f"{code} {name}: OK", flush=True)
            except Exception as exc:
                missing.append(code)
                print(f"{code} {name}: {type(exc).__name__}: {exc}", flush=True)
    finally:
        source.session.close()
    if incoming:
        dates = pepb.parse_dates(history[pepb.DAY])
        history = history.loc[~history[pepb.KEY].apply(tuple, axis=1).isin(replacements)]
        merged = pepb.merge(history, incoming, dates.min().date(), max(day, dates.max().date()))
        insert_rows(pepb.VALUATION_FILE, merged.loc[merged[pepb.DAY].eq(pd.Timestamp(day))], pepb.KEY,
                    replace_keys=replacements)
    if missing:
        raise ValueError(f"指数估值无法补齐 {len(missing)} 项: {', '.join(missing)}")


def main():
    parser = argparse.ArgumentParser(description="补录指定交易日的基础数据")
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("dataset", choices=("charge", "erp", "margin", "pepb"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if args.dataset == "charge":
        backfill_charge(args.day)
    else:
        import akshare as ak

        {"erp": backfill_erp, "margin": backfill_margin, "pepb": backfill_pepb}[args.dataset](args.day, ak)


if __name__ == "__main__":
    main()
