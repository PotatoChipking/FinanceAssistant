from datetime import date, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.collectors.kline_collector import KlineData
from src.core.providers.base import KlineProvider, ProviderRequest, ProviderResponse
from src.core.providers.orchestrator import KlineOrchestrator
from src.core import stock_kline_cache
from src.core.stock_kline_cache import (
    load_cached_daily_klines,
    upsert_daily_klines,
)
from src.web.database import Base
from src.web.models import StockKlineCache


def _session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _bars(start: date, count: int, *, close_base: float = 10, source: str = "mock"):
    return [
        KlineData(
            date=(start + timedelta(days=i)).isoformat(),
            open=close_base + i,
            close=close_base + i,
            high=close_base + i + 1,
            low=close_base + i - 1,
            volume=100 + i,
            source=source,
        )
        for i in range(count)
    ]


class RecordingKlineProvider(KlineProvider):
    name = "recording"
    supports_markets = {"CN", "US", "HK"}

    def __init__(self, response_bars):
        super().__init__()
        self.response_bars = response_bars
        self.requests = []

    async def fetch(self, req: ProviderRequest) -> ProviderResponse:
        self.requests.append(req)
        return ProviderResponse(success=True, data=self.response_bars)


class SequenceKlineProvider(KlineProvider):
    name = "sequence"
    supports_markets = {"CN", "US", "HK"}

    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)
        self.requests = []

    async def fetch(self, req: ProviderRequest) -> ProviderResponse:
        self.requests.append(req)
        return ProviderResponse(success=True, data=self.responses.pop(0))


def _stub_sources(orch: KlineOrchestrator, names: list[str]) -> None:
    def _fake_load(market: str):
        return [(name, {}) for name in names]

    orch._load_enabled_sources = _fake_load


def test_stock_kline_cache_loads_recent_complete_rows(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(stock_kline_cache, "SessionLocal", Session)
    today = date.today()
    db = Session()
    try:
        upsert_daily_klines("CN", "600519", _bars(today - timedelta(days=4), 5), db=db)
        cached, complete = load_cached_daily_klines(
            "CN",
            "600519",
            days=5,
            db=db,
            today=today,
        )

        assert complete is True
        assert len(cached) == 5
        assert cached[-1].date == today.isoformat()
    finally:
        db.close()


def test_kline_orchestrator_uses_sqlite_cache_without_external_fetch(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(stock_kline_cache, "SessionLocal", Session)
    today = date.today()
    db = Session()
    try:
        upsert_daily_klines("CN", "600519", _bars(today - timedelta(days=119), 120), db=db)
    finally:
        db.close()

    provider = RecordingKlineProvider(_bars(today - timedelta(days=29), 30, close_base=110))
    orch = KlineOrchestrator()
    orch.register("recording", lambda cfg: provider)
    orch._get_or_create_instance("recording", {})
    _stub_sources(orch, ["recording"])

    import asyncio

    resp = asyncio.run(
        orch.fetch(ProviderRequest(symbols=("600519",), market="CN", extra=(("days", 120), ("interval", "1d"))))
    )

    assert resp.success
    assert len(resp.data) == 120
    assert resp.provider == "sqlite"
    assert provider.requests == []


def test_kline_orchestrator_fetches_increment_window_when_sqlite_stale(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(stock_kline_cache, "SessionLocal", Session)
    today = date.today()
    db = Session()
    try:
        upsert_daily_klines("CN", "600519", _bars(today - timedelta(days=129), 120), db=db)
    finally:
        db.close()

    provider = RecordingKlineProvider(_bars(today - timedelta(days=29), 30, close_base=110))
    orch = KlineOrchestrator()
    orch.register("recording", lambda cfg: provider)
    orch._get_or_create_instance("recording", {})
    _stub_sources(orch, ["recording"])

    import asyncio

    resp = asyncio.run(
        orch.fetch(ProviderRequest(symbols=("600519",), market="CN", extra=(("days", 120), ("interval", "1d"))))
    )

    assert resp.success
    assert len(provider.requests) == 1
    assert dict(provider.requests[0].extra)["days"] == 30
    assert len(resp.data) == 120


def test_kline_orchestrator_refetches_full_window_on_adjusted_price_drift(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(stock_kline_cache, "SessionLocal", Session)
    today = date.today()
    db = Session()
    try:
        upsert_daily_klines("CN", "600519", _bars(today - timedelta(days=129), 120), db=db)
    finally:
        db.close()

    provider = SequenceKlineProvider(
        [
            _bars(today - timedelta(days=29), 30, close_base=200),
            _bars(today - timedelta(days=119), 120, close_base=200),
        ]
    )
    orch = KlineOrchestrator()
    orch.register("sequence", lambda cfg: provider)
    orch._get_or_create_instance("sequence", {})
    _stub_sources(orch, ["sequence"])

    import asyncio

    resp = asyncio.run(
        orch.fetch(ProviderRequest(symbols=("600519",), market="CN", extra=(("days", 120), ("interval", "1d"))))
    )

    assert resp.success
    assert len(provider.requests) == 2
    assert dict(provider.requests[0].extra)["days"] == 30
    assert dict(provider.requests[1].extra)["days"] == 120
    assert len(resp.data) == 120
    assert resp.data[0].close == 200


def test_stock_kline_cache_resets_on_adjusted_price_drift(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(stock_kline_cache, "SessionLocal", Session)
    day = date.today() - timedelta(days=2)
    db = Session()
    try:
        upsert_daily_klines("CN", "600519", _bars(day, 3, close_base=10), db=db)
        stats = upsert_daily_klines("CN", "600519", _bars(day, 3, close_base=20), db=db)
        cached, complete = load_cached_daily_klines(
            "CN",
            "600519",
            days=3,
            db=db,
            today=date.today(),
        )

        assert stats["reset"] is True
        assert complete is True
        assert [k.close for k in cached] == [20, 21, 22]
    finally:
        db.close()


def test_fresh_date_rejects_old_and_unfinished_bars():
    """要求当天收盘日线时，旧缓存和盘中写入的日线都算不完整"""
    Session = _session_factory()
    day = date(2026, 12, 24)
    with Session() as db:
        upsert_daily_klines("CN", "600519", _bars(day - timedelta(days=4), 5), db=db)

        def complete(fresh_date, fetched_at):
            db.query(StockKlineCache).update({"fetched_at": fetched_at})
            db.commit()
            return load_cached_daily_klines("CN", "600519", days=5, db=db, today=day, fresh_date=fresh_date)[1]

        # fetched_at 是 UTC：06:30 为盘中 14:30，07:20 为收盘后 15:20
        assert complete("2026-12-24", datetime(2026, 12, 24, 6, 30)) is False
        assert complete("2026-12-24", datetime(2026, 12, 24, 7, 20)) is True
        assert complete("2026-12-25", datetime(2026, 12, 25, 7, 20)) is False
        assert complete(None, datetime(2026, 12, 24, 6, 30)) is True


def test_refetch_marks_unchanged_latest_bar_as_checked():
    """收盘后重新拉取即使数值没变，也记下新的核对时间"""
    Session = _session_factory()
    bars = _bars(date(2026, 12, 20), 5)
    with Session() as db:
        upsert_daily_klines("CN", "600519", bars, db=db)
        db.query(StockKlineCache).update({"fetched_at": datetime(2026, 12, 24, 6, 30)})
        db.commit()
        upsert_daily_klines("CN", "600519", bars, db=db)
        assert load_cached_daily_klines("CN", "600519", days=5, db=db, fresh_date="2026-12-24")[1] is True


def test_stale_cache_is_topped_up_by_tencent_without_touching_eastmoney(monkeypatch):
    """复现扫描故障：过期缓存只补 30 条时，腾讯的结果必须被接受"""
    import asyncio

    from src.core.providers.kline import tencent
    from src.core.providers.kline.tencent import TencentKlineProvider

    Session = _session_factory()
    monkeypatch.setattr(stock_kline_cache, "SessionLocal", Session)
    today = date.today()
    history = _bars(today - timedelta(days=216), 217)
    with Session() as db:
        upsert_daily_klines("CN", "600519", history[:200], db=db)
    asked = []

    def fake_fetch(symbol, market, days):
        asked.append(days)
        return history[-days:]

    monkeypatch.setattr(tencent, "_fetch_tencent_klines", fake_fetch)
    backup = RecordingKlineProvider([])
    orch = KlineOrchestrator()
    orch.register("tencent", lambda cfg: TencentKlineProvider(cfg))
    orch.register("recording", lambda cfg: backup)
    for name in ("tencent", "recording"):
        orch._get_or_create_instance(name, {})
    _stub_sources(orch, ["tencent", "recording"])

    resp = asyncio.run(orch.fetch(ProviderRequest(
        symbols=("600519",), market="CN",
        extra=(("days", 200), ("interval", "1d"), ("fresh_date", today.isoformat())),
    )))

    assert resp.success
    assert asked == [30]
    assert backup.requests == []
    assert len(resp.data) == 200
    assert resp.data[-1].date == today.isoformat()


def test_tencent_refusal_is_reported_in_attempts(monkeypatch):
    """腾讯返回 501 时，失败原因要带到最终结果里"""
    import asyncio
    from types import SimpleNamespace

    from src.collectors import kline_collector
    from src.core.providers.kline.tencent import TencentKlineProvider

    monkeypatch.setattr(stock_kline_cache, "SessionLocal", _session_factory())
    monkeypatch.setattr(kline_collector, "sync_get",
                        lambda *args, **kwargs: SimpleNamespace(status_code=501, text="<a href='x'>"))
    orch = KlineOrchestrator()
    orch.register("tencent", lambda cfg: TencentKlineProvider(cfg))
    orch._get_or_create_instance("tencent", {})
    _stub_sources(orch, ["tencent"])

    resp = asyncio.run(orch.fetch(ProviderRequest(
        symbols=("600519",), market="CN", extra=(("days", 200), ("interval", "1d")),
    )))
    assert resp.success is False
    assert resp.attempts == ("tencent: tencent HTTP 501",)
