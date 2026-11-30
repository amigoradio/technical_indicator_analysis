import argparse
from datetime import datetime
from html import escape
import logging
import os
import sys
from zoneinfo import ZoneInfo

from .config import Settings, value
from .calendar import resolve_target
from .charge import read_charge
from .data import DataService, FetchResult
from .email import send
from .erp import read_erp_info
from .etf_flow import collect_etf_flow
from .fund_flow import collect_fund_flows
from .margin import margin_info
from .pepb import read_weekly_rows
from .report import render
from .valuation import read_valuation

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="股票收盘邮件任务")
    parser.add_argument("--force-run", action="store_true")
    parser.add_argument("--scheduled", action="store_true",
                        help="由定时 Actions 触发")
    args = parser.parse_args(argv if argv is not None else [])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout, force=True)
    try:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        weekly = value("REPORT_FREQUENCY", "daily").lower() == "weekly"
        target = resolve_target(now, scheduled=args.scheduled, weekly=weekly)
        if target is None:
            if args.scheduled and weekly:
                logger.info("计划运行对应的一周没有交易日，跳过周报")
            else:
                logger.info("无可用目标交易日，跳过报告")
            return 0
        logger.info("步骤 1/4：读取并验证 Secret 配置")
        settings = Settings.from_env()
        logger.info("Analysis frequency: %s", settings.frequency)
        logger.info("运行时间：%s；目标交易日：%s", now.isoformat(), target)
        unit = "周 K" if settings.frequency == "weekly" else "日 K"
        logger.info("步骤 2/4：抓取最新及最近 120 根历史%s，共 %d 只股票", unit, len(settings.stocks))
        runtime_errors: list[str] = []
        try:
            service = DataService(settings)
        except Exception as exc:
            service = None
            runtime_errors.append(f"数据服务初始化失败：{type(exc).__name__}")
        results: list[FetchResult] = []
        for stock in settings.stocks:
            if service is None:
                results.append(FetchResult(stock, [], error="数据服务不可用"))
                continue
            try:
                results.append(service.fetch(stock, target))
            except Exception as exc:
                logger.exception("股票 %s 处理失败，继续下一只", stock.code)
                results.append(FetchResult(stock, [], error=f"任务处理失败：{type(exc).__name__}"))
        logger.info("步骤 3/4：分析并生成报告，成功 %d/%d", sum(bool(r.bars) for r in results), len(results))
        report_errors = tuple(getattr(settings, "config_errors", ())) + tuple(runtime_errors)
        valuations = {
            result.stock.code: read_valuation(result.stock, target, settings.request_timeout)
            for result in results if result.bars and result.stock.supports_fundamentals
        }
        fund_flows = {}
        if settings.frequency == "daily":
            try:
                closes_by_code = {
                    result.stock.code: {bar.date: bar.close for bar in result.bars}
                    for result in results if result.bars
                }
                fund_flows = collect_fund_flows(settings.stocks, target, now.date(), settings.request_timeout,
                                                closes_by_code=closes_by_code,
                                                scheduled=args.scheduled and os.getenv("GITHUB_EVENT_NAME") == "schedule")
            except Exception as exc:
                logger.warning("资金情况不可用（%s），继续生成报告", type(exc).__name__)
        index_rows = None
        if settings.frequency == "weekly":
            try:
                index_rows = read_weekly_rows(target)
            except (OSError, ValueError) as exc:
                logger.warning("行业估值读取失败（%s）", type(exc).__name__)
        try:
            fundamentals_date = target if args.scheduled else now.date()
            financing = margin_info(fundamentals_date) if settings.frequency == "daily" else None
            erp = read_erp_info(fundamentals_date) if settings.frequency == "daily" else None
            charge = read_charge(target=target) if settings.frequency == "daily" else None
            etf_flow = None
            if settings.frequency == "daily":
                try:
                    etf_flow = collect_etf_flow(target)
                except Exception as exc:
                    logger.warning("ETF 净申赎数据不可用（%s），继续生成报告", type(exc).__name__)
            subject, text, html = render(results, target, report_errors, settings.range_days,
                                         settings.frequency, financing, erp=erp, charge=charge,
                                         fund_flows=fund_flows, valuations=valuations, index_rows=index_rows,
                                         etf_flow=etf_flow)
        except Exception as exc:
            report_errors += (f"报告生成失败：{type(exc).__name__}",)
            subject = f"股票日K收盘报告（报告生成异常）| {target}"
            text = "报告生成失败：\n" + "\n".join(report_errors)
            html = "<html><body><h2>报告生成失败</h2><ul>" + "".join(f"<li>{escape(e)}</li>" for e in report_errors) + "</ul></body></html>"
        if args.force_run:
            subject = "[手动测试] " + subject
        logger.info("步骤 4/4：发送邮件")
        send(settings, subject, text, html)
        logger.info("任务完成")
        return 0
    except UnicodeEncodeError:
        logger.error("邮件编码失败，请检查邮箱配置")
        return 1
    except ValueError as exc:
        logger.error("配置验证失败：%s", exc)
        return 1
    except Exception as exc:
        logger.error("任务失败：%s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
