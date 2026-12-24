"""进程内存记录与归还：每小时记一条占用，收盘后和夜里把用完的内存还给系统。

看日志判断内存涨的原因：
- 归还后 RSS 明显下降、「空闲未还」变小：内存用完没还给系统；
- 归还后降不下来、「在用」很大：有东西一直占着，再看各缓存条目数。
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import logging
import sys
import time
from datetime import datetime, time as clock, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

logger = logging.getLogger(__name__)

PROC_STATUS = Path("/proc/self/status")
RECORD_MINUTE = 35  # 避开 9:26 / 10:01 / 15:05，且正好在每次归还后五分钟
TRIM_TIMES = ((16, 30), (3, 30))
# 盘中和收盘任务时段不归还
QUIET_START, QUIET_END = clock(9, 0), clock(15, 50)

# 日志里的名字: (模块, 变量)。只看已加载的模块，不为了统计去加载或创建
_MODULE_CACHES = {
    "stooq日线": ("src.collectors.kline_collector", "_STOOQ_CACHE"),
    "东财日线": ("src.collectors.kline_collector", "_EASTMONEY_CACHE"),
    "东财分钟": ("src.collectors.kline_collector", "_EASTMONEY_INTRADAY_CACHE"),
    "腾讯分钟": ("src.collectors.kline_collector", "_TENCENT_INTRADAY_CACHE"),
    "新闻": ("src.collectors.news_collector", "_news_cache"),
    "机会发现": ("src.web.api.discovery", "_cache"),
    "盘中扫描": ("src.web.api.agents", "_SCAN_CACHE"),
}
_ORCHESTRATORS = {
    "行情源": "_quote_orchestrator",
    "K线源": "_kline_orchestrator",
    "资金流源": "_capital_flow_orchestrator",
    "事件源": "_events_orchestrator",
    "发现源": "_discovery_orchestrator",
    "截图源": "_chart_orchestrator",
    "新闻源": "_news_orchestrator",
}
_ALERT_CACHES = {
    "提醒行情": "_quote_cache",
    "提醒K线": "_kline_cache",
    "提醒形态": "_price_action_cache",
}


class _Mallinfo2(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena", "ordblks", "smblks", "hblks", "hblkhd",
            "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost",
        )
    ]


def _glibc_function(name: str):
    """取 glibc 函数；macOS、musl 或旧版 glibc 没有时返回 None。"""
    if not sys.platform.startswith("linux"):
        return None
    try:
        return getattr(ctypes.CDLL(None), name, None)
    except OSError:
        return None


def read_process_status() -> dict[str, int | None]:
    """RSS、Swap（MB）和线程数；没有 /proc 的系统返回 None。"""
    result: dict[str, int | None] = {"rss_mb": None, "swap_mb": None, "threads": None}
    try:
        lines = PROC_STATUS.read_text().splitlines()
    except OSError:
        return result
    fields = dict(line.split(":", 1) for line in lines if ":" in line)
    for key, name, unit in (("rss_mb", "VmRSS", 1024), ("swap_mb", "VmSwap", 1024), ("threads", "Threads", 1)):
        value = fields.get(name, "").split()
        if value:
            result[key] = round(int(value[0]) / unit)
    return result


def read_malloc_info() -> dict[str, int | None]:
    """glibc 视角：程序正在用的、用完了但还没还给系统的（MB）。"""
    func = _glibc_function("mallinfo2")
    if func is None:
        return {"malloc_used_mb": None, "malloc_free_mb": None}
    func.restype = _Mallinfo2
    func.argtypes = []
    info = func()
    return {
        "malloc_used_mb": round((info.uordblks + info.hblkhd) / 1048576),
        "malloc_free_mb": round(info.fordblks / 1048576),
    }


def cache_sizes() -> dict[str, int]:
    sizes: dict[str, int] = {}
    for label, (module, attr) in _MODULE_CACHES.items():
        cache = getattr(sys.modules.get(module), attr, None)
        if cache is not None:
            sizes[label] = len(cache)
    orchestrators = sys.modules.get("src.core.providers.orchestrator")
    for label, attr in _ORCHESTRATORS.items():
        instance = getattr(orchestrators, attr, None)
        if instance is not None:
            sizes[label] = len(instance._cache)
    engine = getattr(sys.modules.get("src.core.price_alert_engine"), "ENGINE", None)
    if engine is not None:
        for label, attr in _ALERT_CACHES.items():
            sizes[label] = len(getattr(engine, attr))
    return sizes


def _show(value: int | None, unit: str = "MB") -> str:
    return "未知" if value is None else f"{value}{unit}"


def record_memory() -> dict:
    """记一条内存占用日志。"""
    status, malloc, caches = read_process_status(), read_malloc_info(), cache_sizes()
    logger.info(
        "[内存] RSS %s，Swap %s，线程 %s；在用 %s，空闲未还 %s；缓存条目 %s",
        _show(status["rss_mb"]), _show(status["swap_mb"]), _show(status["threads"], ""),
        _show(malloc["malloc_used_mb"]), _show(malloc["malloc_free_mb"]),
        " ".join(f"{label}={size}" for label, size in caches.items()) or "无",
    )
    return {**status, **malloc, "caches": caches}


def trim_memory() -> dict | None:
    """回收垃圾对象并让 glibc 归还空闲内存；不支持的系统跳过并返回 None。"""
    malloc_trim = _glibc_function("malloc_trim")
    if malloc_trim is None:
        logger.info("[内存] 当前系统没有 glibc malloc_trim，跳过归还")
        return None
    malloc_trim.argtypes, malloc_trim.restype = [ctypes.c_size_t], ctypes.c_int
    before, malloc_before = read_process_status(), read_malloc_info()
    started = time.perf_counter()
    collected = gc.collect()
    malloc_trim(0)  # ctypes 调用期间不占 GIL，其他线程照常运行
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    after, malloc_after = read_process_status(), read_malloc_info()
    logger.info(
        "[内存] 归还完成：RSS %s → %s，Swap %s → %s，在用 %s → %s，空闲未还 %s → %s，回收对象 %d 个，耗时 %d 毫秒",
        _show(before["rss_mb"]), _show(after["rss_mb"]),
        _show(before["swap_mb"]), _show(after["swap_mb"]),
        _show(malloc_before["malloc_used_mb"]), _show(malloc_after["malloc_used_mb"]),
        _show(malloc_before["malloc_free_mb"]), _show(malloc_after["malloc_free_mb"]),
        collected, elapsed_ms,
    )
    return {"before": before, "after": after, "elapsed_ms": elapsed_ms}


class MemoryMonitorScheduler:
    def __init__(self, timezone: str = "Asia/Shanghai"):
        self.timezone = ZoneInfo(timezone)
        self.scheduler = AsyncIOScheduler(timezone=timezone)

    def _now(self) -> datetime:
        return datetime.now(self.timezone)

    async def _record_job(self) -> None:
        try:
            await asyncio.to_thread(record_memory)
        except Exception:
            logger.exception("[内存] 记录异常")

    async def _trim_job(self) -> None:
        # 任务可能因进程繁忙而迟到，再确认一次不在盘中
        if QUIET_START <= self._now().time() < QUIET_END:
            logger.info("[内存] 盘中时段，跳过归还")
            return
        try:
            await asyncio.to_thread(trim_memory)
        except Exception:
            logger.exception("[内存] 归还异常")

    def start(self) -> None:
        common = {"replace_existing": True, "coalesce": True, "max_instances": 1, "misfire_grace_time": 600}
        # 启动两分钟后先记一条，作为这次重启的基线
        self.scheduler.add_job(
            self._record_job, "cron", minute=RECORD_MINUTE, id="memory_record",
            next_run_time=self._now() + timedelta(minutes=2), **common,
        )
        for hour, minute in TRIM_TIMES:
            self.scheduler.add_job(
                self._trim_job, "cron", hour=hour, minute=minute, id=f"memory_trim_{hour:02d}{minute:02d}", **common,
            )
        self.scheduler.start()

    def shutdown(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            pass
