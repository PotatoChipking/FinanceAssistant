"""持仓页批量 K 线摘要接口。"""

import asyncio
import threading
import time

import pytest

from src.web.api import klines


def _payload(*items):
    return klines.KlineSummaryBatchRequest(items=[{"symbol": s, "market": m} for s, m in items])


@pytest.fixture
def summary(monkeypatch):
    def use(func):
        monkeypatch.setattr(klines.KlineCollector, "get_kline_summary", lambda self, symbol: func(symbol))

    return use


def test_one_failure_keeps_the_rest(summary):
    """单只报错或市场不认识，只有它自己为空，顺序与请求一致"""

    def fake(symbol):
        if symbol == "BAD":
            raise RuntimeError("接口挂了")
        return {"trend": symbol}

    summary(fake)
    rows = asyncio.run(klines.get_kline_summary_batch(_payload(("600519", "CN"), ("BAD", "CN"), ("X", "??"), ("00700", "HK"))))
    assert rows == [
        {"symbol": "600519", "market": "CN", "summary": {"trend": "600519"}},
        {"symbol": "BAD", "market": "CN", "summary": None},
        {"symbol": "X", "market": "??", "summary": None},
        {"symbol": "00700", "market": "HK", "summary": {"trend": "00700"}},
    ]
    assert asyncio.run(klines.get_kline_summary_batch(_payload())) == []


def test_concurrency_is_capped(summary):
    """两批同时来，全进程同时计算的也不超过上限"""
    lock, running, peak = threading.Lock(), [0], [0]

    def fake(symbol):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.02)
        with lock:
            running[0] -= 1
        return {"trend": symbol}

    summary(fake)

    async def run():
        await asyncio.gather(
            klines.get_kline_summary_batch(_payload(*[(f"A{i}", "CN") for i in range(12)])),
            klines.get_kline_summary_batch(_payload(*[(f"B{i}", "CN") for i in range(12)])),
        )

    asyncio.run(run())
    assert 1 < peak[0] <= klines.BATCH_CONCURRENCY


def test_slow_stock_does_not_hold_the_batch(summary, monkeypatch):
    """一只很慢时到点先返回其余，下一轮复用它没算完的结果而不重复排队"""
    release, calls = threading.Event(), []

    def fake(symbol):
        calls.append(symbol)
        if symbol == "SLOW":
            release.wait(5)
        return {"trend": symbol}

    summary(fake)
    monkeypatch.setattr(klines, "SUMMARY_BATCH_TIMEOUT", 0.2)

    async def run():
        first = await klines.get_kline_summary_batch(_payload(("SLOW", "US"), ("600519", "CN")))
        await klines.get_kline_summary_batch(_payload(("SLOW", "US")))
        release.set()
        return first, await klines.get_kline_summary_batch(_payload(("SLOW", "US")))

    first, last = asyncio.run(run())
    assert [row["summary"] for row in first] == [None, {"trend": "600519"}]
    assert last[0]["summary"] == {"trend": "SLOW"}
    assert calls.count("SLOW") == 1
