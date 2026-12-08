# 每日收盘任务

## 时间与运行方式

“每日 6 点”按收盘后的北京时间 **18:00** 实现。工作流 `.github/workflows/daily-close.yml` 的 cron 为 `0 10 * * 1-5`（UTC），周一至周五运行。GitHub 定时任务可能排队延迟，不保证整点送达；工作流必须位于默认分支。公开仓库长期无活动时 GitHub 可能停用 schedule，需在 Actions 中重新启用。

定时任务使用统一交易日历，周末和节假日直接跳过。定时任务在收盘后运行并取当天数据。手动运行在北京时间超过 16:00 后取当天数据，16:00 及之前取上一个交易日数据。

手动测试：进入 **Actions → Daily closing report → Run workflow**，选择分支并执行。`force_run` 只控制邮件中的手动测试标记，目标交易日仍由统一交易日历和北京时间 16:00 收盘时间决定。定时触发始终使用正常模式。

手动运行保留数据校验、重试与回退，不会伪造尚未收盘的数据。Run workflow 按钮需工作流文件已推送至默认分支且 Actions 已启用。

任务按股票串行处理，每次请求前随机间隔 2–5 秒，每源默认尝试两次。SDK 请求在可终止的独立进程中执行，默认 60 秒硬超时，包含连接和初始化时间，防止第三方 SDK 挂死后无法回退。Actions 整个 job 最长 120 分钟，包含安装依赖；很大的股票清单或很长的超时可能超出此上限。

## Actions Secrets

所有配置在仓库 `Settings → Secrets and variables → Actions` 的 **Secrets** 中设置。GitHub Secret 名称不区分大小写，工作流统一写 `STOCK_LIST`，因此界面中原有的 `stock_list` 同样适用。本地环境兼容小写 `stock_list`，优先使用 `STOCK_LIST`。

| Secret | 必填 / 默认值 | 用途 |
| --- | --- | --- |
| `STOCK_LIST` | 必填 | 英文分号分隔，如 `600519;000001;hk00700`；自动去空白、去重；港股必须有 `hk` 前缀，`hk700` 自动补齐到 `hk00700` |
| `EMAIL_SENDER` | 必填 | 发件人邮箱 |
| `EMAIL_PASSWORD` | 必填 | 邮箱 SMTP 授权码；邮箱需开启 SMTP 服务 |
| `EMAIL_RECEIVERS` | 收件人邮箱 | 英文逗号分隔；空字符串发给自己 |
| `EMAIL_SENDER_NAME` | `可爱炒股小秘` | 发件人显示名称 |
| `EMAIL_SMTP_HOST` | 常用域名自动识别 | 自定义 SMTP 主机；企业邮箱等未知域名必须设置 |
| `EMAIL_SMTP_PORT` | 常用域名默认端口，否则 465 | 端口号 |
| `EMAIL_SMTP_SECURITY` | 465 用 `ssl`，其余用 `starttls` | 仅允许加密 SMTP；可显式覆盖 |
| `DATA_REQUEST_TIMEOUT` | `60` | 单次请求硬超时秒数，范围 5–300 |
| `DATA_RETRY_ATTEMPTS` | `2` | 每股票每数据源的总尝试次数，范围 1–3 |

自动识别：QQ / Foxmail、163、阿里云、默认 SSL 465；Gmail、Outlook、Hotmail、Live 默认 STARTTLS 587。以邮箱服务商实际 SMTP 配置为准；可通过 SMTP Secrets 覆盖。多个收件人共享同一份邮件，`To` 中可见彼此地址。

## Longbridge 配置

参考 `daily_stock_analysis-main/data_provider/longbridge_fetcher.py` 及其 Actions 参数，支持以下两种认证。认证成功不代表具有全部市场行情权限，需确认长桥账户已开通所需 A 股 / 港股日 K 权限。未配置长桥时不访问长桥；配置不完整、无权限、超时或无当日日 K 时记录失败并继续 Akshare。

| Secret | 用途 |
| --- | --- |
| `LONGBRIDGE_APP_KEY` | 传统 API Key 三件套之一 |
| `LONGBRIDGE_APP_SECRET` | 传统 API Key 三件套之一 |
| `LONGBRIDGE_ACCESS_TOKEN` | 传统 API Key 三件套之一 |
| `LONGBRIDGE_OAUTH_CLIENT_ID` | OAuth 认证的公开 client ID |
| `LONGBRIDGE_OAUTH_TOKEN_CACHE_B64` | 已授权 SDK token 缓存文件的 Base64 文本，供无交互任务恢复 |
| `LONGBRIDGE_SECRET_WRITER_TOKEN` | 仅授权当前仓库的 fine-grained GitHub PAT，仓库权限为 Secrets → Read and write |

LONGBRIDGE_STATIC_INFO_TTL_SECONDS	长桥 static_info 进程内缓存秒数（默认 86400，0=不缓存）
LONGBRIDGE_CONNECTION_COOLDOWN_SECONDS	长桥连接关闭类异常后的冷却秒数（默认 15；冷却期内临时跳过 Longbridge，避免频繁重连）
LONGBRIDGE_ENABLE_OVERNIGHT	设置为 false
LONGBRIDGE_PUSH_CANDLESTICK_MODE	K 线推送模式：realtime 或 confirmed（默认 realtime）

PRICE_RANGE_DAYS	顶部/底部判断区间的 K 线根数（默认 60，允许 10-360）。20 根使用 20%/80% 阈值，60 根使用 18%/82%，120 根使用 15%/85%。

传统认证需同时提供三个 Secret。两种认证均提供时，完整的 API Key 三件套优先。OAuth 需同时提供 client ID 与缓存 Secret。如果只有 App Key 且无 Access Token，兼容将 App Key 视为 OAuth client ID。

OAuth 缓存来自已完成授权的长桥 SDK，原始文件位置为 `~/.longbridge/openapi/tokens/<client_id>`。可使用参考项目的 `scripts/generate_longbridge_oauth_token.py` 在本地生成，然后将该文件内容转换为 Base64，填入 `LONGBRIDGE_OAUTH_TOKEN_CACHE_B64`。任务会校验 JSON 格式并恢复至 SDK 约定路径，不会打开浏览器或等待交互授权。

要启用自动续期，在仓库的 Settings → Secrets and variables → Actions 中添加仓库级 Secret `LONGBRIDGE_SECRET_WRITER_TOKEN`。创建 fine-grained PAT 时选择此仓库并授予 Secrets 的 Read and write 权限。日线和周线共用同一个并发组，防止两次运行同时轮换凭证。写回时 GitHub CLI 通过标准输入接收新凭证并加密上传。

- 传统 API Key 模式每隔至少 7 天调用 SDK 续期一次。周期从仓库 Secret 的最后更新时间算起。续期成功后写回 `LONGBRIDGE_ACCESS_TOKEN`，当前运行也会使用新值。
- OAuth 模式使用 SDK 在实际请求时自动刷新，随后把有变化的 SDK 缓存写回 `LONGBRIDGE_OAUTH_TOKEN_CACHE_B64`。两种认证均配置时，续期也优先使用完整的 API Key 三件套。
- 若凭证在任务排队期间已更新，这次运行会使用备用行情源。若 SDK 已无法续期，需重新授权并更新初始 Secret。缓存文件包含敏感令牌，不要提交到仓库、写入 Actions cache 或上传为 artifact。

工作流使用 Ubuntu 24.04 + Python 3.12。本地建议 Python 3.12，也支持 Windows Python 3.14。2026-11-13 核实 PyPI 最新版本为 Akshare 1.20.39、Longbridge 5.4.0；依赖使用 `akshare>=1.20.39`、`longbridge>=5.4.0`，不设置版本上限。Baostock 固定为已验证的 `0.9.4`，避免旧版服务器端点导致连接失败。Akshare 要求 Python >=3.11；Longbridge 5.4.0 提供 Windows 和 Linux Python 3.12 安装包（Linux x86_64 要求 glibc >=2.28，Ubuntu 24.04 满足）。Actions 安装时升级依赖并打印三个数据源的实际版本，方便定位后续问题。

Longbridge 统一使用 SDK 默认接入点，无需配置区域或 URL。已移除 `LONGPORT_REGION`、`LONGBRIDGE_REGION`、`LONGBRIDGE_HTTP_URL`、`LONGBRIDGE_QUOTE_WS_URL`、`LONGBRIDGE_TRADE_WS_URL` 配置；初始化时也会忽略本地环境遗留的这些覆盖值。旧 GitHub Secrets 可删除，即使保留也不会由工作流传入。

## 数据与失败语义

- A 股：Longbridge（配置后）→ Akshare → Baostock。
- 港股：Longbridge（配置后）→ Akshare；失败显示“未能获得数据”，不调用 Baostock。
- A 股 ETF（`51xxxx`、`52xxxx`、`56xxxx`、`58xxxx`、`15xxxx`、`16xxxx`、`18xxxx`）在 Akshare 使用 `fund_etf_hist_em` 专用接口；普通 A 股使用 `stock_zh_a_hist`。Baostock 仅作为普通沪深 A 股的兜底，不用于 ETF 或港股。
- GitHub Runner 的公共出口 IP 可能触发 Akshare Eastmoney `Push2RateLimitError`。ETF 遇到该错误时会尝试 Akshare 的新浪 ETF 历史接口（上海使用 `sh` 前缀、深圳使用 `sz` 前缀）；两者均失败才记录 ETF 数据源错误。ETF 不会再调用 Baostock。
- 统一模型会将这些代码标记为 `asset_type=ETF`，并设置 `supports_fundamentals=false`、`adjustment=none`。后续增加财务、估值或分红复权功能时，必须先检查该标记：ETF 跳过 PE、EPS、净利润、分红和股票复权逻辑，只使用 ETF 的行情与技术指标。
- 所有数据源使用不复权日线，以展示实际成交收盘价。MA5/10/20 和相邻交易记录涨跌幅也使用不复权价格，除权除息时可能跳变，与行情软件的复权指标可能不同。
- 标准模型统一 `date/open/high/low/close/volume/amount`。成交量单位为股：Akshare A 股历史接口的手转换为股，港股历史接口直接使用股；Longbridge、Baostock 使用股。成交额为当地货币（A 股人民币、港股港元）。
- 必须含北京时间当天日 K，且价格、成交量、成交额和高低价关系有效，才接受该源结果。空数据、缺当天记录、重复日期或无效价格均触发重试及回退。不同源的历史数据不会混合拼接。
- 不把上一交易日收盘价伪装为当日数据。节假日、停牌、接口延迟或不可用均可能缺少当天 K 线；报告会展示缺失状态。只有存在有效历史记录时才能给出最近日期，无法仅凭缺失记录准确区分休市与数据源故障。
- 单股票失败不会阻止其他股票和邮件；全部股票失败仍发状态邮件，之后以退出码 1 标记 Actions 失败。节假日全部缺数据也采用此行为。部分失败会在报告与日志中展示，任务仍成功。
- 运行采用错误收集模式：无效股票条目会被跳过并写入报告；可选配置错误使用安全默认值并写入报告；单只股票、数据源、超时、分析或报告行错误都会记录后继续下一项。任务会尽量走到 SMTP 发送步骤。只有发件人、授权码、邮箱地址或 SMTP 参数本身无效时，无法建立发送通道，邮件无法发送；此时只能依靠 Actions 日志修复配置。
- 少于两根 K 线时涨跌幅显示 `—`，不足相应周期时均线显示 `—`。
- 邮件固定分为三部分：第一部分逐只列出 A 股股票 / ETF 的数据源、K 线和技术分析及个股错误；第二部分逐只列出港股相同内容；第三部分只显示跨股票的整体错误（例如配置、数据服务初始化或报告生成失败），没有整体错误时隐藏该部分。
- 邮件含 HTML 表格与纯文本正文，HTML 内容会转义。SMTP 认证失败或部分收件人被拒收会导致任务失败；不自动重发邮件，避免部分收件人重复收到。

## 日志与排查

生产 Actions 只执行依赖安装和四个业务步骤：配置验证 → 数据抓取 → 分析与报告 → 邮件发送，不以离线单元测试作为行情任务的前置门禁。这样测试断言或模拟接口的变化不会阻止真实任务发送状态邮件。数据日志包含股票、源、日期范围、请求间隔、尝试次数、耗时、返回 K 线数量与回退原因。

SDK 原始异常可能包含带凭证的 URL，所以日志只记录 SDK 异常类型与检查提示；自行构造的验证错误会显示具体原因。邮件正文也不会包含原始 SDK 异常。日志不打印授权码、令牌、整个环境或配置对象；长桥行情包打印被关闭。

首次部署后，手动运行 `Daily closing report`，验证真实行情权限与 SMTP 投递。点击本次运行，再打开 `report` job 的各步骤可查看日志，业务日志位于 `Fetch, analyze and email daily close` 步骤。此项目的离线测试使用模拟接口，不访问真实行情服务、不发邮件。若登录失败，先检查授权码、SMTP 开关、服务商限制和长桥行情权限。

## 本地开发与扩展

第二策略为 SAR 与均线排列，指标实现位于 `indicators.py`，策略规则位于 `strategies.py`，供后续策略复用。做多基础条件为 SAR 翻红、MA5 > MA10 > MA20 > MA60、MA60 拐头向上、股价站上 MA60；做空为全部反向条件。基础条件满足后，VWAP、ADX/+DI/-DI、MA120V、连续三日 OBV、RSI 各贡献一档可信度，最高 5 档。ADX 不超过 25、做多 RSI 低于 40、做空 RSI 高于 60 时判定无行情；做多 RSI 40-70、做空 RSI 50-60 时各加一档。MA60 斜率至少需要 61 根日 K。任意相邻均线相对间距不超过 0.5% 视为粘合，排列不明确或数据不足均不操作。邮件展示策略一和策略二的结论，以及策略二的可信度和原因。

### 策略三（K线形态）

日报用日 K，周报用周 K。两者都复用 `PRICE_RANGE_DAYS` 根 K 线的收盘价位置及顶部、底部阈值。形态开始前一根到完成当根逐根判断周期位置，出现过对应阶段才标记形态。历史数据不足时无法判断阶段。邮件的策略三结论列出信号名称。

| 底部形态 | 顶部形态 | 判定口径 |
| --- | --- | --- |
| 看涨吞没 | 看跌吞没 | 2 根。先阴后阳或先阳后阴，第二根开盘严格超出前收，收盘严格超出前开，反向包住第一根实体。 |
| 曙光初现 | 乌云盖顶 | 2 根。第一根为长阴或长阳，第二根反向，开盘低于或高于前收，收盘进入第一根实体内部至少一半，恰好一半计入。 |
| 看涨孕线 | 看跌孕线 | 2 根。第一根为长阴或长阳，第二根实体在首根实体内，大小至多为首根实体的一半。 |
| 镊子底 | 镊子顶 | 至少 2 根。连续两根的最低价或最高价偏差不超过 0.3%，后一根收盘向反转方向移动。 |
| 红三兵 | 三只乌鸦 | 3 根。连续长阳或长阴，收盘逐根抬高或降低，后两根开盘位于前根实体内，沿趋势方向一侧的影线至多为实体的 30%。 |
| 多方炮 | 空方炮 | 3 根。阳阴阳或阴阳阴，中间实体小于两侧，末根收盘高于或低于第一根收盘。 |
| 早晨之星 | 黄昏之星 | 3 根。首尾为反向长实体，中间实体至多是首根实体的一半，位于首根中点的极值侧，末根实体至少是首根的一半且收盘收复或回吐过半（含恰好一半）。中间实体与两侧实体都严格分离且位于同一极值侧时，在形态名称后加 `[跳空]`。 |
| 上涨两颗星 | 下跌三颗星 | 分别 3 根、4 根。长阳或长阴之后，连续两根或三根小实体在冲量 K 线的收盘附近窄幅整理。 |
| 塔形底 | 塔形顶 | 5 根起。第一根是长阴或长阳，中间至少三根小实体横盘，末根反向长实体的收盘突破整理区。 |
| 仙人指路 | 墓碑线 | 1 根。仙人指路的上影至少是实体两倍，下影至多等于实体。墓碑线的实体位于全幅最低 10%，上影至少占全幅 70%。 |

长实体的默认标准为至少占本根高低价差的 60%。共振检查形态完成当根与随后三根 K 线，形态被收盘反向穿过其最高价或最低价后失效。共振要求同一根 K 线收盘同向跨过至少两类关键位置。平台默认取形态完成前 10 根 K 线的最高和最低价，高低差至多为最低价的 8%。均线检查 MA20、MA60、MA120，并分别使用前后两根 K 线各自对应的均线值。黄金分割位取形态完成前完整周期的最高、最低价，按反转方向计算 23.6%、38.2%、50%、61.8%、78.6%。同类的多个命中位置全部列出，计作一类。日报原有九转信号归入策略三，沿用日 K 计算。

#### 跳空信号

开盘严格高于前一根最高价或低于前一根最低价时，按开盘跳空分类。关键位取前 60 根内已确认的摆动高低点、双底或双顶颈线、10/20/40/60 根窄幅平台的边沿、以及 MA5/10/20/60 中至少三条均线聚集的区间。平台宽度至多为区间最低价的 8%，均线聚集区宽度至多为其较低均线值的 2%。这些位置仅使用开盘前已完成的 K 线。

| 邮件名称 | 判定方式 |
| --- | --- |
| 向上突破跳空、向下跌破跳空 | 开盘和收盘都越过前一根 K 线之外的关键区边界。有近 10 根 K 线形成的平台时，开盘和收盘也要越过平台边界。成交量达到前 20 根均量的 1.5 倍时加 `[放量]`。 |
| 向上跳空试探压力、向下跳空试探支撑 | 开盘没越过关键区，盘中触及关键区，收盘回到原来一侧。 |
| 向上跳空假突破（诱多）、向下跳空假跌破（诱空） | 开盘跨过关键区，当根或随后 3 根内回补缺口并收回关键区内或原来一侧。首次确认时显示。 |
| 向上中继跳空、向下中继跳空 | 过去 3 根内已通过收盘完成突破或跌破，之后收盘一直守住原边界，当前顺势跳空，且前段走势未达下述加速乖离条件。 |
| 向上衰竭跳空、向下衰竭跳空 | 跳空前 10 根顺势涨跌至少 8%，后 5 根快于前 5 根，跳空前的收盘价与 MA20 顺势偏离至少 5%，且跳空前一根或当根已在对应的阶段极值区。随后 3 根内完整回补缺口并反向收过跳空开盘价时确认。 |

建议 Python 3.12，安装依赖后设置同名环境变量：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade -r requirements.txt
$env:STOCK_LIST = '600519;hk00700'
$env:EMAIL_SENDER = 'your-email@qq.com'
$env:EMAIL_PASSWORD = 'your-smtp-authorization-code'
.\.venv\Scripts\python -m stock_report
```

`.env.example` 是配置清单，程序不会自动加载 `.env`。请使用当前 shell 环境变量或 IDE 的安全环境配置。

```text
stock_report/
  config.py          环境变量验证与 SMTP 默认值
  models.py          Stock / DailyBar 统一模型与日 K 校验
  providers/         Akshare / Baostock / Longbridge 适配器
  data.py            源优先级、市场路由、进程超时、重试、回退
  analysis.py        纯计算，输入 DailyBar，不依赖数据源
  report.py          HTML 与纯文本报告
  email.py           SMTP 发送
  __main__.py        任务编排与退出码
```

新增源：增加适配器模块，实现 `fetch(stock, start, end) -> list[DailyBar]`，统一不复权价格、日期、成交量单位，再在 `data.py` 的 `PROVIDERS` 按优先级注册模块路径和市场。无需修改分析或邮件逻辑。新增凭证时同步更新工作流 env、`.env.example` 与本文档。

新增指标：在 `analysis.py` 编写基于统一 K 线模型的纯计算，再在 `report.py` 展示结果。MACD / RSI / SAR / 布林线 / 背离等以及周线分析尚未实现。

本地开发验证：

```powershell
python -m unittest discover -s tests -v
python -m compileall -q stock_report tests
```

测试覆盖优先级、回退、过期数据拒绝、进程超时与异常脱敏、成交量转换、SMTP SSL / STARTTLS、默认收件人、HTML 转义、均线，以及全失败 / 部分成功 / 周末和收盘前的任务行为。测试不会访问真实行情服务，也不会发送真实邮件；生产工作流不会自动执行该测试步骤。
