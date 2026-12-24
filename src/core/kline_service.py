"""K-line service helpers backed by KlineOrchestrator."""

from __future__ import annotations

from src.core.http import run_sync
from src.core.providers import ProviderRequest, ProviderResponse, get_kline_orchestrator
from src.core.providers.base import is_intraday_interval
from src.models.market import MarketCode


def _market_value(market: MarketCode | str) -> str:
    return market.value if isinstance(market, MarketCode) else str(market or "CN").upper()


def _fetch_response_sync(req: ProviderRequest, cache_ttl_sec: float | None) -> ProviderResponse:
    orch = get_kline_orchestrator()
    return run_sync(orch.fetch(req, cache_ttl_sec=cache_ttl_sec))


def fetch_kline_response_sync(
    symbol: str,
    market: MarketCode | str,
    *,
    days: int = 60,
    interval: str = "1d",
    cache_ttl_sec: float | None = None,
    refresh_intraday: bool = False,
    fresh_date: str | None = None,
) -> ProviderResponse:
    """fresh_date(仅 A 股日线)：本地缓存必须含该交易日收盘后的日线，否则重新拉取。"""

    normalized_interval = str(interval or "1d")
    ttl = cache_ttl_sec
    if ttl is None:
        ttl = 45 if normalized_interval.lower() in {"1min", "5min", "1", "5", "5m"} else 60
    req = ProviderRequest(
        symbols=(symbol,),
        market=_market_value(market),
        extra=(("days", int(days or 60)), ("interval", normalized_interval))
        + ((("fresh_date", fresh_date),) if fresh_date else ()),
        refresh=refresh_intraday and is_intraday_interval(normalized_interval),
    )
    return _fetch_response_sync(req, ttl)


def fetch_klines_sync(
    symbol: str,
    market: MarketCode | str,
    *,
    days: int = 60,
    interval: str = "1d",
    cache_ttl_sec: float | None = None,
    refresh_intraday: bool = False,
    fresh_date: str | None = None,
) -> list:
    resp = fetch_kline_response_sync(
        symbol,
        market,
        days=days,
        interval=interval,
        cache_ttl_sec=cache_ttl_sec,
        refresh_intraday=refresh_intraday,
        fresh_date=fresh_date,
    )
    if not resp.success:
        return []
    return resp.data or []
