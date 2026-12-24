"""内存记录与归还。"""

import asyncio
import ctypes
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.core import memory_monitor as mm

CN = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def proc_status(monkeypatch, tmp_path):
    path = tmp_path / "status"
    path.write_text("Name:\tpython\nVmRSS:\t 1126400 kB\nVmSwap:\t  102400 kB\nThreads:\t28\n")
    monkeypatch.setattr(mm, "PROC_STATUS", path)


def test_record_logs_memory_and_cache_sizes(proc_status, caplog):
    """每小时记录含 RSS、Swap、线程数和主要缓存条目数"""
    from src.collectors import kline_collector, news_collector  # noqa: F401

    with caplog.at_level(logging.INFO, logger=mm.__name__):
        data = mm.record_memory()
    assert (data["rss_mb"], data["swap_mb"], data["threads"]) == (1100, 100, 28)
    assert {"stooq日线", "东财日线", "东财分钟", "腾讯分钟", "新闻"} <= data["caches"].keys()
    assert "RSS 1100MB，Swap 100MB，线程 28" in caplog.text
    assert "东财日线=" in caplog.text


def test_every_listed_cache_exists():
    """统计里点名的缓存都真实存在，改名后测试会提醒"""
    import importlib

    from src.core.price_alert_engine import ENGINE
    from src.core.providers import orchestrator

    for module, attr in mm._MODULE_CACHES.values():
        len(getattr(importlib.import_module(module), attr))
    for attr in mm._ORCHESTRATORS.values():
        assert hasattr(orchestrator, attr)
    for name in ("quote", "kline", "capital_flow", "events", "discovery", "chart", "news"):
        getattr(orchestrator, f"get_{name}_orchestrator")()
    for attr in mm._ALERT_CACHES.values():
        assert hasattr(ENGINE, attr)
    assert mm._ORCHESTRATORS.keys() <= mm.cache_sizes().keys()


def test_unsupported_system_is_skipped(monkeypatch, tmp_path, caplog):
    """没有 /proc 和 glibc 的系统照常记录，归还安全跳过"""
    monkeypatch.setattr(mm, "PROC_STATUS", tmp_path / "missing")
    monkeypatch.setattr(mm.sys, "platform", "darwin")
    with caplog.at_level(logging.INFO, logger=mm.__name__):
        assert mm.record_memory()["rss_mb"] is None
        assert mm.trim_memory() is None
    assert "RSS 未知" in caplog.text and "跳过归还" in caplog.text


def test_trim_calls_malloc_trim(proc_status, monkeypatch, caplog):
    """归还时先回收对象再调用 malloc_trim(0)，并记录前后占用和耗时"""
    calls = []
    trim = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_size_t)(lambda pad: calls.append(pad) or 1)
    monkeypatch.setattr(mm, "_glibc_function", lambda name: trim if name == "malloc_trim" else None)
    with caplog.at_level(logging.INFO, logger=mm.__name__):
        result = mm.trim_memory()
    assert calls == [0]
    assert result["elapsed_ms"] >= 0
    assert "归还完成：RSS 1100MB → 1100MB" in caplog.text


@pytest.mark.parametrize("text, expected", [("2026-12-25T08:59", 1), ("2026-12-25T09:26", 0), ("2026-12-25T15:49", 0), ("2026-12-25T16:30", 1)])
def test_trim_never_runs_in_trading_hours(monkeypatch, text, expected):
    """9:00–15:50 即使任务迟到也不归还"""
    calls = []
    monkeypatch.setattr(mm, "trim_memory", lambda: calls.append(1))
    scheduler = mm.MemoryMonitorScheduler()
    monkeypatch.setattr(scheduler, "_now", lambda: datetime.fromisoformat(text).replace(tzinfo=CN))
    asyncio.run(scheduler._trim_job())
    assert len(calls) == expected


def test_scheduler_registers_jobs():
    """注册每小时记录和 16:30、03:30 两次归还，启动两分钟后先记一条"""

    async def run():
        scheduler = mm.MemoryMonitorScheduler()
        now = scheduler._now()
        scheduler.start()
        jobs = {job.id: job for job in scheduler.scheduler.get_jobs()}
        first = (jobs["memory_record"].next_run_time - now).total_seconds()
        times = {(j.next_run_time.hour, j.next_run_time.minute) for k, j in jobs.items() if k != "memory_record"}
        scheduler.shutdown()
        return jobs.keys(), first, times

    ids, first, times = asyncio.run(run())
    assert ids == {"memory_record", "memory_trim_1630", "memory_trim_0330"}
    assert 100 < first < 140
    assert times == {(16, 30), (3, 30)}
