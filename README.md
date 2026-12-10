# Technical Indicators Analysis
基于技术指标对股票日线、周线K线进行分析，辅助个人交易决策。

> ⚠️ **风险提示**：本项目所有工具、指标计算结果仅作为个人学习研究参考，项目代码99%是AI编写，**不构成任何投资建议**。股市有风险，投资需谨慎。

## 📌 项目简介
本项目实现常见技术指标的计算与行情分析，读取K线数据，自动识别信号，用于辅助观察标的日线、周线级别走势，为个人买卖决策提供参考。

## 每日收盘邮件

已实现 Python + GitHub Actions 定时任务：周一至周五北京时间 **18:00** 获取最近收盘交易日的 A 股、港股日 K，发送包含开高低收、涨跌幅、成交量、成交额及 MA5/10/20 的邮件。数据源、分析、报告与邮件发送独立分层。

日线邮件在总结上方显示 `margin.csv` 中最新融资余额、融资净增量、百分位和交易日期，并用柱状图展示最近 10 个交易日的融资余额与融资净增量。黄色表示融资余额，淡蓝色表示融资净增量。融资数据不存在时显示“无法获取数据”，距当前超过 10 天时显示“没有最新数据”，历史交易日缺失时显示“数据不完整”。

1. 将本项目推送到 GitHub 仓库的默认分支，并启用 Actions。
2. 在 `Settings → Secrets and variables → Actions → New repository secret` 配置 `STOCK_LIST`、`EMAIL_SENDER`、`EMAIL_PASSWORD`。例如 `STOCK_LIST=600519;000001;hk00700`。
3. 按需配置 `EMAIL_RECEIVERS`（逗号分隔，留空发给发件人）及 `EMAIL_SENDER_NAME`（默认“可爱炒股小秘”）。
4. 进入 Actions → Daily closing report → Run workflow 手动验证；`force_run` 只为报告添加“手动测试”标记，目标交易日仍按统一交易日历和北京时间 16:00 收盘时间决定。之后自动定时运行。

未配置长桥时，A 股使用 Akshare → Baostock，港股使用 Akshare。配置 Longbridge 后优先使用长桥。任务采用错误收集模式：失败股票、无效股票条目、数据源、分析和报告错误都会写入状态邮件并继续处理，尽量保证邮件送达；只有邮件配置本身错误时无法发送。

完整配置、Longbridge OAuth、日志、休市处理、测试和扩展方法见 [运行与开发说明](docs/daily-close.md)。生产定时任务不会先执行离线单元测试，以避免测试失败阻断状态邮件发送。

## 本地回测

填写 `backtest.example.toml` 的副本，然后在项目根目录运行 `python -m stock_report.backtest backtest.toml`。回测逐日调用收盘日报的分析函数，并生成 `dayDetail.csv` 和 `summary.csv`。配置字段、模拟成交和过拟合检查口径见 [本地回测说明](docs/backtest.md)。

## 沪深融资余额

GitHub Actions 周一至周五北京时间 17:00 触发，按 A 股交易日历跳过周末和节假日。每次查询截至目标日期的最近 3 个交易日，将沪深两市数据齐全的日期写入 CSV，对尚未发布的日期直接跳过。历史数据通过本地脚本补录，CSV 保留最近五年。CSV 变更提交到触发任务的分支，GitHub 的定时触发使用仓库默认分支。

所有定时任务共用 `stock_report.calendar.resolve_target()`。定时触发时，只有当天是交易日才运行。手动触发时，北京时间超过 16:00 取当天交易日数据，16:00 及之前取上一个交易日数据。交易日历优先使用 `ak.tool_trade_date_hist_sina()`，失败时使用 BaoStock `query_trade_dates`，其中的 `is_trading_day` 字段包含节假日信息。

在项目根目录运行以下命令，可从交易所重新校验并补齐最近五年。深交所按交易日逐次请求，每次间隔至少 1 秒，全量校验通常需要二十多分钟。完成后可检查 Git 差异并手动提交。

```sh
python -m pip install -r requirements.txt
python -m stock_report.margin repair
```

融资余额和融资净增量均以亿元计。净增量按上一交易日计算，上一交易日缺值时留空。3 年和 5 年百分比是各交易日余额在对应回看窗口内的历史百分位（小于等于当日余额的样本占比，范围 0–100），以 CSV 保留范围内可用的样本计算。

其他业务可调用 `stock_report.margin.read_margin()` 离线读取 [margin.csv](csv_data/margin.csv)。新增数据集可以复用 `stock_report.csv_store.CsvStore` 的读写、按日期校验与去重逻辑，也可调用 `.github/workflows/daily-base-info.yml`，传入其 Python 更新模块和 CSV 相对路径。

Daily Base Info 为 ERP、融资余额、涨跌幅统计和指数估值分别设定 5、8、6、60 分钟时限。单个模块超时或失败后，工作流继续执行余下模块，并尝试提交已更新的 CSV。模块失败记录在任务摘要，采集失败在提交步骤之后反映到任务状态。融资余额会继续检查余下交易日，指数估值每完成 5 个有数据的指数就保存一批。

基础数据任务同时维护 ERP。中证全指（000985）的 PE-TTM 取自中证官网行情接口的 `peg` 字段。日常更新查询最近 30 个自然日，官网不可用或没有有效数据时才调用 `stock_zh_index_value_csindex`。本地运行 `python -m stock_report.erp repair` 可重建最近十年历史，校验通过后整体替换 CSV。脚本在各数据接口调用前默认等待 3 秒。股债利差按 `(100 / 中证全指 PETTM) - 10年国债收益率` 计算，CSV 输出保留两位小数。[erp.csv](csv_data/erp.csv)

基础数据任务还会将 A 股涨跌幅统计写入 [charge.csv](csv_data/charge.csv)。统计范围为代码 `60`、`00`、`300`、`688` 开头的股票，排除停牌以及名称包含 `etf`、`st`、`reit`、`lof` 的标的。`python -m stock_report.charge update --scheduled` 在交易日北京时间 16:00 后获取当天快照，按东方财富、新浪、腾讯顺序尝试，每个数据源最多等待 90 秒。全部来源失败时保留已有数据，并将本次更新标为失败。CSV 保留最近一年。

## 技术指标规划

当前已实现日线 MA5/10/20；以下指标及周线分析为后续规划：
- MACD（金叉 / 死叉识别）
- RSI（超买 / 超卖）
- SAR（翻红 / 翻绿）
- 布林线（上中下轨）
- 均线（多头排列 / 空头排列）
- 顶背离 / 底背离
- 九转序列
- 一阳穿多均，断头铡刀

## 📋 功能规划
- 读取标的日K、周K行情数据
- 计算上述技术指标
- 识别指标信号、输出分析结果
- 指标可视化（后续迭代）

## 🤝 参与与反馈
欢迎提交 Issue 反馈问题、提出想法，也欢迎提交 PR 贡献代码。
