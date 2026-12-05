"""Render per-instrument technical analysis."""
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import base64
from io import BytesIO
from html import escape

from .analysis import Analysis, analyze
from .charge import ChargeInfo
from .data import FetchResult
from .erp import ErpInfo
from .fund_flow import FundFlow
from .margin import MarginInfo
from .etf_flow import EtfFlowInfo
from .valuation import Valuation


def number(value: float | None) -> str:
    return "—" if value is None else f"{value:,.2f}"


def _margin_number(value: object) -> str:
    if value is None:
        return "—"
    try:
        if value != value:
            return "—"
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return escape(str(value))


def _margin_balance_range(value: object) -> str | None:
    try:
        balance = Decimal(str(value))
    except InvalidOperation:
        return None
    if not balance.is_finite() or balance <= 0:
        return None
    if balance < 15000:
        return "底部区间"
    if balance < 20000:
        return "中下区间"
    if balance < 25000:
        return "中上区间"
    return "顶部区间"


def _charge_chart(info: ChargeInfo) -> str | None:
    if not info.rows:
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import font_manager
        from matplotlib.ticker import FuncFormatter, MaxNLocator
        import numpy as np
        rows = info.rows
        labels = [day.strftime("%m-%d") for day, *_ in rows]
        up5, up98 = ([row[index] for row in rows] for index in (1, 2))
        down5, down98 = ([-row[index] for row in rows] for index in (3, 4))
        totals = np.array([row[5] for row in rows])
        positions = np.arange(len(rows))
        font = next((item for item in font_manager.fontManager.ttflist
                     if any(token in item.name.lower() for token in
                            ("noto sans cjk", "source han", "microsoft yahei", "simhei", "wenquanyi"))), None)
        if font:
            labels_text = ("涨幅大于5%", "涨幅大于9.8%", "跌幅大于5%", "跌幅大于9.8%", "统计股票总数")
            ylabel, title = "股票数量", "最近十个交易日市场涨跌数量"
        else:
            labels_text = ("Up >5%", "Up >9.8%", "Down >5%", "Down >9.8%", "Total")
            ylabel, title = "Stocks", "Market breadth (10 sessions)"
        figure, axis = plt.subplots(figsize=(8.0, 4.0), dpi=150)
        try:
            axis.bar(positions, 2 * totals, bottom=-totals, width=0.76,
                     color="#dedede", label=labels_text[4])
            width = 0.32
            left = positions - width / 2
            right = positions + width / 2
            axis.bar(left, up5, width, color="#f6d77a", label=labels_text[0])
            axis.bar(right, up98, width, color="#d69e00", label=labels_text[1])
            axis.bar(left, down5, width, color="#9bd7f5", label=labels_text[2])
            axis.bar(right, down98, width, color="#1976b8", label=labels_text[3])
            axis.axhline(0, color="#555555", linewidth=0.8)
            axis.set_xticks(positions, labels)
            axis.yaxis.set_major_locator(MaxNLocator(integer=True))
            axis.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}"))
            font_props = font_manager.FontProperties(fname=font.fname) if font else None
            axis.set_ylabel(ylabel, fontproperties=font_props)
            axis.set_title(title, fontproperties=font_props)
            axis.grid(axis="y", alpha=0.25)
            axis.legend(ncols=3, prop=font_props)
            figure.tight_layout()
            output = BytesIO()
            figure.savefig(output, format="png", facecolor="white")
            return base64.b64encode(output.getvalue()).decode("ascii")
        finally:
            plt.close(figure)
    except Exception:
        return None


def _margin_chart(rows: tuple[tuple[date, float, float], ...]) -> str | None:
    if not rows:
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import font_manager
        import numpy as np

        labels = [day.strftime("%m-%d") for day, _, _ in rows]
        balances = [float(balance) for _, balance, _ in rows]
        changes = [float(change) if change == change else 0.0 for _, _, change in rows]
        positions = np.arange(len(rows))
        chart_font = next(
            (font for font in font_manager.fontManager.ttflist
             if any(token in font.name.lower() for token in
                    ("noto sans cjk", "source han", "microsoft yahei", "simhei",
                     "wenquanyi", "droid sans fallback"))),
            None,
        )
        if chart_font:
            plt.rcParams["font.family"] = chart_font.name
            balance_label = "融资余额"
            change_label = "融资净增量"
            axis_label = "亿元"
            title = "最近十个交易日融资余额与融资净增量"
        else:
            # A runner without a CJK font would render Chinese as empty boxes.
            balance_label = "Margin balance"
            change_label = "Net margin change"
            axis_label = "CNY 100m"
            title = "Margin balance and net change (10 sessions)"
        figure, axis = plt.subplots(figsize=(7.2, 3.6), dpi=150)
        width = 0.36
        axis.bar(positions - width / 2, balances, width, label=balance_label, color="#f2c94c")
        axis.bar(positions + width / 2, changes, width, label=change_label, color="#9bd7f5")
        axis.set_xticks(positions, labels)
        axis.set_ylabel(axis_label)
        axis.set_title(title)
        axis.grid(axis="y", alpha=0.25)
        axis.legend()
        figure.tight_layout()
        output = BytesIO()
        figure.savefig(output, format="png", facecolor="white")
        plt.close(figure)
        return base64.b64encode(output.getvalue()).decode("ascii")
    except Exception:
        return None


def _volume_text(value: bool | None) -> str:
    return "是" if value else "否" if value is not None else "数据不足"


def _price_position_text(percentile: float | None, position: str) -> str:
    if percentile is None or position != "区间中部":
        return position
    if percentile <= 30:
        return "中下部"
    if percentile < 70:
        return "中部"
    return "中上部"


def _strategy_three_text(analysis: Analysis) -> tuple[str, list[str]]:
    strategy = analysis.strategy_three
    summaries, details = [], []
    for signal in strategy.signals:
        stage, direction = ("阶段底部", "看涨") if signal.direction > 0 else ("阶段顶部", "看跌")
        label = signal.name + ("[跳空]" if signal.body_gap else "")
        summaries.append(label + ("（共振）" if signal.crossed_levels else ""))
        detail = f"{signal.formed_on} {stage} {signal.stage_percentile:.1f}% · {label}"
        if signal.crossed_levels:
            verb = "突破" if signal.direction > 0 else "跌破"
            detail += f" · {analysis.latest.date} {direction}多重共振（{verb}{'、'.join(signal.crossed_levels)}）"
        details.append(detail)
    if strategy.nine_turn:
        summaries.append(strategy.nine_turn)
        details.append(strategy.nine_turn)
    if not details:
        details.append("周期位置数据不足" if analysis.range_percentile is None else "无信号")
    return "、".join(dict.fromkeys(summaries)) if summaries else details[0], details


def _colored_action(value: str) -> str:
    if value == "做多":
        return "<span style='color:#d00000'>做多</span>"
    if value == "做空":
        return "<span style='color:#008000'>做空</span>"
    return escape(value)


def _colored_indicator_text(value: str) -> str:
    """Color only indicator state words; surrounding explanation stays black."""
    escaped = escape(value)
    return (escaped.replace("顶背离", "<span style='color:#008000'>顶背离</span>")
            .replace("底背离", "<span style='color:#d00000'>底背离</span>")
            .replace("超买", "<span style='color:#d00000'>超买</span>")
            .replace("超卖", "<span style='color:#008000'>超卖</span>"))


def _color_indicator_markup(value: str) -> str:
    """Color indicator labels in an already escaped HTML fragment."""
    labels = (
        ("顶背离", "#008000"),
        ("底背离", "#d00000"),
        ("超买", "#d00000"),
        ("超卖", "#008000"),
    )
    for label, color in labels:
        value = value.replace(label, f"<span style='color:{color}'>{label}</span>")
    return value


def _colored_sar_text(value: str) -> str:
    """Color the complete SAR state, including a recent reversal label."""
    color = "#008000" if "绿色" in value else "#d00000" if "红色" in value else None
    escaped = escape(value)
    return f"<span style='color:{color}'>{escaped}</span>" if color else escaped


def _erp_text(erp: ErpInfo | None) -> str:
    if erp is None:
        return "股权风险溢价：无法获取数据"

    def two_decimals(value: Decimal) -> str:
        return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")

    valuation = ""
    if erp.percentile < 20:
        valuation = "；大盘很贵"
    elif erp.percentile > 80:
        valuation = "；大盘便宜"
    return (
        f"股权风险溢价：交易日期 {erp.trade_date}；中证全指 PE-TTM {two_decimals(erp.pe)}；"
        f"10 年国债收益率 {two_decimals(erp.bond_yield)}%；"
        f"股债利差 {two_decimals(erp.spread)} 个百分点；"
        f"10 年百分比 {two_decimals(erp.percentile)}%{valuation}"
    )


def _fund_flow_text(flow: FundFlow | None) -> str:
    if flow is None or not flow.amount:
        return ""
    direction = "流入" if flow.amount > 0 else "流出"
    currency = "港元" if flow.currency == "HKD" else "元"
    amount = f"{abs(flow.amount):,.2f}"
    labels = "、".join(label for label in (flow.streak, flow.divergence) if label)
    status = f"（{labels}）" if labels else ""
    return f"主力资金净{direction} {amount} {currency}{status}"


def _fund_flow_html(text: str) -> str:
    if not text:
        return ""
    markup = escape(text)
    for label, color in (("主力出货", "#008000"), ("主力抄底", "#d00000")):
        markup = markup.replace(label, f"<span style='color:{color}'>{label}</span>")
    return f"<p>资金情况：{markup}</p>"


def render(results: list[FetchResult], target: date, errors: tuple[str, ...] = (), range_days: int = 60,
           frequency: str = "daily", margin: MarginInfo | None = None, *,
           erp: ErpInfo | None = None, charge: ChargeInfo | None = None,
           fund_flows: dict[str, FundFlow] | None = None,
           valuations: dict[str, Valuation | None] | None = None,
           index_rows: list[tuple[str, ...]] | None = None,
           etf_flow: EtfFlowInfo | None = None) -> tuple[str, str, str]:
    period_name = "周K" if frequency == "weekly" else "日K"
    subject = f"股票{period_name}收盘报告 | {target}"
    groups = {"CN": [], "HK": []}
    summary_rows = []
    for result in results:
        name = next((bar.instrument_name for bar in result.bars if bar.instrument_name), "名称暂缺")
        analysis = None
        analysis_error = ""
        if result.bars:
            try:
                analysis = analyze(result.bars, range_days, frequency=frequency)
            except Exception as exc:
                analysis_error = f"技术分析失败：{type(exc).__name__}"
        action = "不操作"
        second_action = "不操作"
        third_summary, third_details = "—", []
        divergence = "无"
        change_text = "—"
        if analysis is not None:
            action = "做多" if analysis.long_score else "做空" if analysis.short_score else "不操作"
            second_action = analysis.strategy_two.action
            third_summary, third_details = _strategy_three_text(analysis)
            if analysis.change_pct is not None:
                change = round(analysis.change_pct, 2)
                change_text = f"{change:+.2f}%" if change else "0.00%"
            if analysis.macd_divergences or analysis.rsi_divergences:
                divergence = "背离"
        groups[result.stock.market].append((result, name, analysis, analysis_error, action, third_details))
        summary_rows.append((result.stock.code, name, change_text, divergence, action, second_action, third_summary))
    text = [subject]
    html = [f"<h2>{escape(subject)}</h2>"]
    if frequency == "weekly":
        text.append("各行业情况")
        html.append("<h3>各行业情况</h3>")
        if index_rows:
            columns = ("简称", "股息率", "PE-TTM", "PB", "PE百分比", "PB百分比")
            text.append(" | ".join(columns))
            text.extend(" | ".join(row) for row in index_rows)
            headers = "".join(f"<th>{escape(column)}</th>" for column in columns)
            rows = ["<tr>" + "".join(f"<td>{escape(value)}</td>" for value in row) + "</tr>"
                    for row in index_rows]
            html.append("<table border='1' cellpadding='6' cellspacing='0'>"
                        f"<thead><tr>{headers}</tr></thead><tbody>{''.join(rows)}</tbody></table>")
        else:
            text.append("无法获取数据")
            html.append("<p>无法获取数据</p>")
    if frequency == "daily":
        text.append("基本面信息")
        html.append("<h3>基本面信息</h3>")
        if margin is None or margin.latest_date is None:
            text.append("融资信息：无法获取数据")
            html.append("<p>融资信息：无法获取数据</p>")
        else:
            status = f"；状态：{margin.status}" if margin.status else ""
            balance_range = _margin_balance_range(margin.balance)
            balance_text = f"融资余额 {_margin_number(margin.balance)} 亿元"
            if balance_range:
                balance_text += f"（处于{balance_range}）"
            chart = _margin_chart(margin.recent)
            text.extend([
                f"融资信息：交易日期 {margin.latest_date}；{balance_text}；"
                f"融资净增量 { _margin_number(margin.change) } 亿元；"
                f"融资余额3年百分比 { _margin_number(margin.percentile_3y) }%；"
                f"融资余额5年百分比 { _margin_number(margin.percentile_5y) }%{status}",
            ])
            text.append("最近十个交易日融资数据（日期 | 融资余额(亿) | 融资净增量）")
            text.extend(
                f"{day} | {_margin_number(balance)} | {_margin_number(change)}"
                for day, balance, change in margin.recent
            )
            html.append(
                f"<p>融资信息：交易日期 {escape(str(margin.latest_date))}；"
                f"{balance_text}；"
                f"融资净增量 {_margin_number(margin.change)} 亿元；"
                f"融资余额3年百分比 {_margin_number(margin.percentile_3y)}%；"
                f"融资余额5年百分比 {_margin_number(margin.percentile_5y)}%"
                f"{f'；状态：{escape(margin.status)}' if margin.status else ''}</p>"
            )
            if chart:
                html.append(
                    "<p><img alt='最近十个交易日融资数据柱状图' "
                    f"style='max-width:100%;height:auto' src='data:image/png;base64,{chart}'></p>"
                )
        erp_line = _erp_text(erp)
        text.append(erp_line)
        html.append(f"<p>{escape(erp_line)}</p>")
        if etf_flow:
            details = "；".join(f"{name} {amount:+.2f} 亿元" for name, amount in etf_flow.by_type)
            text.append(f"{etf_flow.label}；总净申赎金额 {etf_flow.total:+.2f} 亿元；{details}")
            html.append(f"<p>{escape(etf_flow.label)}；总净申赎金额 {etf_flow.total:+.2f} 亿元；{escape(details)}</p>")
        if charge and charge.rows:
            columns = ("交易日期", "涨幅>5%", "涨幅>9.8%", "跌幅>5%", "跌幅>9.8%", "统计股票总数")
            ice_point = any(day == target and down5 > 2000
                            for day, _, _, down5, _, _ in charge.rows)
            text.append("市场涨跌数量（冰点）" if ice_point else "市场涨跌数量")
            text.append(" | ".join(columns))
            text.extend(" | ".join(map(str, row)) for row in charge.rows)
            badge = " <span style='color:#9bd7f5'>冰点</span>" if ice_point else ""
            html.append(f"<p>市场涨跌数量{badge}</p>")
            chart = _charge_chart(charge)
            if chart:
                html.append("<p><img alt='最近十个交易日市场涨跌数量柱状图' "
                            f"style='max-width:100%;height:auto' src='data:image/png;base64,{chart}'></p>")
            else:
                headers = "".join(f"<th>{escape(column)}</th>" for column in columns)
                rows = ["<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
                        for row in charge.rows]
                html.append("<table border='1' cellpadding='6' cellspacing='0'>"
                            f"<thead><tr>{headers}</tr></thead><tbody>{''.join(rows)}</tbody></table>")
        else:
            text.append("市场涨跌数量：无法获取数据")
            html.append("<p>市场涨跌数量：无法获取数据</p>")
    text.append("总结")
    third_heading = "策略三（阶段反转与九转）" if frequency == "daily" else "策略三（阶段反转）"
    text.append(f"代码 | 名称 | 涨跌情况 | 背离情况 | 策略一（MACD） | 策略二（SAR与均线） | {third_heading}")
    text.extend(" | ".join(row) for row in summary_rows)
    html.append("<h3>总结</h3>"
            "<table border='1' cellpadding='6' cellspacing='0'><thead><tr>"
            "<th>代码</th><th>名称</th><th>涨跌情况</th><th>背离情况</th><th>策略一（MACD）</th>"
            f"<th>策略二（SAR与均线）</th><th>{third_heading}</th></tr></thead><tbody>")
    html.extend(
        f"<tr><td>{escape(code)}</td><td>{escape(name)}</td><td>{change_text}</td><td>{divergence}</td>"
        f"<td>{_colored_action(action)}</td><td>{_colored_action(second_action)}</td><td>{escape(third)}</td></tr>"
        for code, name, change_text, divergence, action, second_action, third in summary_rows
    )
    html.append("</tbody></table><h3>一、A股股票 / ETF 分析</h3>")
    for market in ("CN", "HK"):
        if market == "HK":
            text.append("\n二、港股分析")
            html.append("<h3>二、港股分析</h3>")
        if not groups[market]:
            text.append("无")
            html.append("<p>无配置标的</p>")
            continue
        for result, name, analysis, analysis_error, action, third_details in groups[market]:
            display = f"{result.stock.code}（{name}）"
            text.append(f"\n[{display}]\n类型: {result.stock.asset_type}\n数据来源: {result.source or '无'}")
            html.append(
                f"<section><h4 style='font-size:18px;margin-bottom:4px'>{escape(display)} "
                f"<span style='font-size:14px;font-weight:normal'>类型：{escape(result.stock.asset_type)}；"
                f"数据来源：{escape(result.source or '无')}</span></h4>"
            )
            if not result.bars:
                error = result.error or "未能获得数据"
                if "未能获得数据" not in error:
                    error = "未能获得数据；" + error
                text.append(f"个股错误: {error}")
                html.append(f"<p class='error'>个股错误：{escape(error)}</p></section>")
                continue
            if analysis is None:
                text.append(f"个股错误: {analysis_error}")
                html.append(f"<p class='error'>个股错误：{escape(analysis_error)}</p></section>")
                continue
            if result.stock.supports_fundamentals and valuations is not None:
                valuation = valuations.get(result.stock.code)
                if valuation is None:
                    line = "估值：PE-TTM —，PB —"
                else:
                    line = (f"估值（{valuation.date}）：PE-TTM {number(valuation.pe_ttm)}，"
                            f"PB {number(valuation.pb)}")
                text.append(line)
                html.append(f"<p>{escape(line)}</p>")
            try:
                ma5 = analysis.moving_averages[5]
                previous_ma5 = sum(bar.close for bar in result.bars[-6:-1]) / 5 if len(result.bars) >= 6 else None
                macd_signals = [analysis.macd_zone]
                if analysis.macd_cross != "无":
                    macd_signals.append(analysis.macd_cross)
                    if ma5 is not None and analysis.latest.close > ma5 and analysis.macd_cross == "金叉":
                        macd_signals.append("站上5日线")
                    if ma5 is not None and analysis.latest.close < ma5 and analysis.macd_cross == "死叉":
                        macd_signals.append("跌破5日线")
                    if ma5 is not None and previous_ma5 is not None and ((
                            analysis.macd_cross == "金叉" and analysis.latest.close > ma5 and ma5 > previous_ma5) or (
                            analysis.macd_cross == "死叉" and analysis.latest.close < ma5 and ma5 < previous_ma5)):
                        macd_signals.append("5日线拐头")
                macd_text = "，".join(macd_signals)
                if analysis.macd_divergences:
                    macd_text = f"{macd_text}{chr(12289)}{chr(12289).join(analysis.macd_divergences)}"
                macd_text = " ".join(macd_signals + list(analysis.macd_divergences))
                rsi_details = []
                rsi = analysis.trend.rsi
                if rsi is not None:
                    if rsi >= 70:
                        rsi_details.append(f"RSI(14) 超买（{number(rsi)}）")
                    elif rsi <= 30:
                        rsi_details.append(f"RSI(14) 超卖（{number(rsi)}）")
                if analysis.rsi_divergences:
                    rsi_details.append(f"RSI 与价格：{'、'.join(analysis.rsi_divergences)}")
                sar_text = f"SAR：{analysis.sar.direction}"
                if analysis.sar.recent_reversal != "无":
                    sar_text += f"（{analysis.sar.recent_reversal}）"
                position_text = _price_position_text(analysis.range_percentile, analysis.range_position)
                fund_text = (_fund_flow_text(fund_flows.get(result.stock.code))
                             if frequency == "daily" and fund_flows else "")
                strategy_two_summary = f"策略二（SAR与均线）结论: {analysis.strategy_two.action}"
                strategy_one_html = (f"<p><strong>策略一（MACD）结论：</strong>"
                                     f"{_colored_action(action)}</p>")
                strategy_two_html = (f"<p><strong>策略二（SAR与均线）结论：</strong>"
                                     f"{_colored_action(analysis.strategy_two.action)}</p>")
                if analysis.strategy_two.action in ("做多", "做空"):
                    strategy_two_summary += (f"；可信度: {analysis.strategy_two.confidence}/5；"
                                             f"{analysis.strategy_two.reason}")
                    strategy_two_html = (
                        f"<p><strong>策略二（SAR与均线）结论：</strong>{_colored_action(analysis.strategy_two.action)}"
                        f"（可信度 {analysis.strategy_two.confidence}/5）："
                        f"{escape(analysis.strategy_two.reason)}</p>"
                    )
                text.extend([
                    f"收盘: {number(analysis.latest.close)}，涨跌: {number(analysis.change_pct)}%",
                    f"MACD: {macd_text}",
                    f"{analysis.range_days}根{period_name}股价位置百分比: {number(analysis.range_percentile)}%（{position_text}）",
                    f"今日量能高于前120日均量: {_volume_text(analysis.volume_above_ma120)}；连续3日放量: {_volume_text(analysis.volume_above_ma120_three_days)}",
                    *([f"资金情况：{fund_text}"] if fund_text else []),
                    f"策略一（MACD）结论: {action}",
                    sar_text,
                    f"均线排列: {analysis.alignment.direction}；K线位置: {analysis.alignment.candle_position}",
                    *rsi_details,
                    strategy_two_summary,
                    third_heading,
                    *third_details,
                ])
                html.append("".join([
                    f"<p>收盘：{number(analysis.latest.close)}；涨跌：{number(analysis.change_pct)}%</p>",
                    f"<p>MACD：{escape(macd_text)}</p>",
                    f"<p>{analysis.range_days}根{period_name}股价位置百分比：{number(analysis.range_percentile)}%（{position_text}）</p>",
                    f"<p>今日量能高于前120日均量：{_volume_text(analysis.volume_above_ma120)}；连续3日放量：{_volume_text(analysis.volume_above_ma120_three_days)}</p>",
                    _fund_flow_html(fund_text),
                    strategy_one_html,
                    f"<p>{_colored_sar_text(sar_text)}</p>",
                    f"<p>均线排列：{analysis.alignment.direction}；K线位置：{analysis.alignment.candle_position}</p>",
                    *(f"<p>{_colored_indicator_text(detail)}</p>" for detail in rsi_details),
                    strategy_two_html,
                    f"<p><strong>{third_heading}</strong></p>",
                    *(f"<p>{escape(detail)}</p>" for detail in third_details),
                    "</section>",
                ]))
            except Exception as exc:
                error = f"技术分析失败：{type(exc).__name__}"
                text.append(f"个股错误: {error}")
                html.append(f"<p class='error'>个股错误：{escape(error)}</p></section>")
    if errors:
        text.extend(["\n三、整体错误信息", *[f"- {error}" for error in errors]])
        html.append("<h3>三、整体错误信息</h3><ul>" + "".join(f"<li>{escape(error)}</li>" for error in errors) + "</ul>")
    html = [_color_indicator_markup(fragment) if "MACD：" in fragment else fragment for fragment in html]
    body = "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><style>.error{color:#b00020}section{margin:12px 0 20px}</style><body>" + "".join(html) + "</body></html>"
    return subject, "\n".join(text), body
