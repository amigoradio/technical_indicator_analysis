"""Longbridge auth and endpoints follow daily_stock_analysis's conventions."""

import base64
from datetime import date, datetime, time
import json
import logging
import os
from pathlib import Path
from tempfile import gettempdir
from time import sleep

from filelock import FileLock

from ..config import value
from ..models import HISTORY_BAR_LIMIT, DailyBar, Stock

logger = logging.getLogger(__name__)
_QUOTE_LOCK_PATH = Path(gettempdir()) / "technical-indicator-analysis-longbridge.lock"
_QUOTE_INTERVAL_SECONDS = 0.15


def configured() -> bool:
    if value("LONGBRIDGE_SKIP_STALE_CREDENTIALS") == "true":
        return False
    return any(value(key) for key in ("LONGBRIDGE_APP_KEY", "LONGBRIDGE_OAUTH_CLIENT_ID",
                                      "LONGBRIDGE_APP_SECRET", "LONGBRIDGE_ACCESS_TOKEN"))


def legacy_credentials() -> tuple[str, str, str]:
    return (value("LONGBRIDGE_APP_KEY"), value("LONGBRIDGE_APP_SECRET"),
            value("LONGBRIDGE_ACCESS_TOKEN"))


def oauth_client_id() -> str:
    if all(legacy_credentials()):
        return ""
    return value("LONGBRIDGE_OAUTH_CLIENT_ID") or (
        value("LONGBRIDGE_APP_KEY") if not value("LONGBRIDGE_ACCESS_TOKEN") else ""
    )


def oauth_cache_path(client: str) -> Path:
    if not client or client in (".", "..") or any(c in client for c in ("/", "\\", ":")):
        raise ValueError("OAuth client id 格式无效")
    return Path.home() / ".longbridge" / "openapi" / "tokens" / client


def decode_oauth_cache(encoded: str) -> bytes:
    payload = base64.b64decode("".join(encoded.split()), validate=True)
    decoded = json.loads(payload)
    if not isinstance(decoded, dict) or not decoded:
        raise ValueError("OAuth token cache 必须为非空 JSON 对象")
    return payload


def reject_interactive_auth(_url: str) -> None:
    raise RuntimeError("OAuth 缓存失效，请更新 LONGBRIDGE_OAUTH_TOKEN_CACHE_B64")


def build_config():
    from longbridge.openapi import Config

    for key in tuple(os.environ):
        if key.startswith("LONGBRIDGE_") and not os.environ[key].strip():
            del os.environ[key]
    os.environ.setdefault("LONGBRIDGE_PRINT_QUOTE_PACKAGES", "false")
    # Ignore retired overrides, including those inherited from a local shell.
    # The SDK must choose endpoints just as Config.from_oauth(oauth) does.
    for name in ("LONGPORT_REGION", "LONGBRIDGE_REGION", "LONGBRIDGE_HTTP_URL",
                 "LONGBRIDGE_QUOTE_WS_URL", "LONGBRIDGE_TRADE_WS_URL"):
        os.environ.pop(name, None)
    extra = {"enable_print_quote_packages": False}
    credentials = legacy_credentials()
    if all(credentials):
        logger.info("Longbridge 使用 API Key 认证")
        return Config.from_apikey(*credentials, **extra)
    client = oauth_client_id()
    if client:
        logger.info("Longbridge 使用 OAuth 认证")
        try:
            from longbridge.openapi import OAuthBuilder

            cache = oauth_cache_path(client)
            encoded = value("LONGBRIDGE_OAUTH_TOKEN_CACHE_B64")
            # Keep any SDK-refreshed token during this run instead of restoring stale tokens.
            if encoded and not cache.exists():
                payload = decode_oauth_cache(encoded)
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(payload)
                cache.chmod(0o600)
            if not cache.exists() or not isinstance(json.loads(cache.read_bytes()), dict):
                raise ValueError("缺少有效 OAuth token cache")
            oauth = OAuthBuilder(client).build(reject_interactive_auth)
            return Config.from_oauth(oauth, **extra)
        except Exception as exc:
            logger.warning("Longbridge OAuth 初始化失败（%s）", type(exc).__name__)
            raise RuntimeError("OAuth 不可用，请检查缓存与 SDK 版本") from None
    raise ValueError("Longbridge 需要完整 API Key 三件套或 OAuth client 与 token cache")


def quote_request(method: str, *args, **kwargs):
    from longbridge.openapi import QuoteContext

    # Workers share an OS lock that releases even if a request times out
    # and its worker is terminated.
    logger.info("Longbridge %s 等待请求锁", method)
    with FileLock(_QUOTE_LOCK_PATH):
        sleep(_QUOTE_INTERVAL_SECONDS)
        logger.info("Longbridge %s 初始化认证配置", method)
        config = build_config()
        logger.info("Longbridge %s 建立行情连接", method)
        ctx = QuoteContext(config)
        sleep(_QUOTE_INTERVAL_SECONDS)
        logger.info("Longbridge %s 调用行情接口", method)
        return getattr(ctx, method)(*args, **kwargs)


def get_name(stock: Stock) -> str:
    infos = quote_request("static_info", [stock.longbridge_symbol])
    if infos:
        return infos[0].name_cn or infos[0].name_en or ""
    return ""


def fetch(stock: Stock, start: date | None, end: date, *, frequency: str = "daily",
          history_limit: int = HISTORY_BAR_LIMIT) -> list[DailyBar]:
    from longbridge.openapi import AdjustType, Period
    from zoneinfo import ZoneInfo

    if frequency == "weekly":
        candles = quote_request(
            "history_candlesticks_by_offset",
            symbol=stock.longbridge_symbol, period=Period.Week, adjust_type=AdjustType.ForwardAdjust,
            forward=False, count=history_limit, time=datetime.combine(end, time(23, 59, 59)),
        )
    else:
        candles = quote_request("history_candlesticks_by_date",
                                stock.longbridge_symbol, Period.Day, AdjustType.ForwardAdjust, start, end)
    bars = []
    for candle in candles or []:
        timestamp = candle.timestamp
        if isinstance(timestamp, datetime):
            day = (timestamp.astimezone(ZoneInfo("Asia/Shanghai"))
                   if timestamp.tzinfo else timestamp).date()
        else:
            day = datetime.fromtimestamp(int(timestamp), ZoneInfo("Asia/Shanghai")).date()
        bars.append(DailyBar(day, *(float(getattr(candle, key))
                                   for key in ("open", "high", "low", "close", "volume")),
                             float(candle.turnover) if candle.turnover is not None else None))
    return bars
