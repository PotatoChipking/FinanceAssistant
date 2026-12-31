"""竞价早盘调度器：9:26 竞价、10:01 早盘、15:05 结算，各留三分钟重试。"""

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from src.core.auction_plan import run_phase
from src.models.market import MARKETS, MarketCode

logger = logging.getLogger(__name__)

# 阶段: (时, 首个分钟, 最后一个分钟)；行情不齐就等下一分钟，最后一次有多少算多少
SLOTS = {"auction": (9, 26, 29), "open10": (9, 41, 44), "open30": (10, 1, 4), "close": (15, 5, 8)}


class AuctionPlanScheduler:
    def __init__(self, timezone: str = "Asia/Shanghai"):
        self.scheduler = AsyncIOScheduler(timezone=timezone)

    async def _job(self, phase: str, final: bool) -> None:
        if not MARKETS[MarketCode.CN].is_trading_day():
            return
        try:
            result = await run_phase(phase, notify=phase in ("auction", "open30"), final=final)
            logger.log(logging.INFO if result["status"] == "ok" else logging.DEBUG, "[竞价] %s: %s", phase, result)
        except Exception:
            logger.exception("[竞价] %s 执行异常", phase)

    def start(self) -> None:
        for phase, (hour, first, last) in SLOTS.items():
            for minute in range(first, last + 1):
                self.scheduler.add_job(
                    self._job, "cron", args=[phase, minute == last], day_of_week="mon-fri", hour=hour, minute=minute,
                    id=f"auction_{phase}_{minute}", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=50,
                )
        self.scheduler.start()

    def shutdown(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            pass
