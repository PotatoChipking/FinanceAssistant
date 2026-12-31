"""休市日：节假日不推送、不跑定时任务，手动触发不受影响。"""

import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from src.core import auction_plan_scheduler, breakout_validity_scheduler, paper_trading_scheduler, scheduler, sector_valuation_scheduler
from src.models.market import MARKETS, MarketCode, MarketDef

CN = MARKETS[MarketCode.CN]
SH = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def closed(monkeypatch):
    monkeypatch.setattr(MarketDef, "is_trading_day", lambda self, day=None: False)


@pytest.fixture
def open_day(monkeypatch):
    monkeypatch.setattr(MarketDef, "is_trading_day", lambda self, day=None: True)


def test_new_year_and_first_session():
    assert CN.is_trading_day(date(2026, 12, 31))
    assert not any(CN.is_trading_day(date(2027, 1, d)) for d in (1, 2, 3))
    assert CN.is_trading_day(date(2027, 1, 4))
    assert not CN.is_trading_time(datetime(2027, 1, 1, 10, 1, tzinfo=SH))
    assert CN.is_trading_time(datetime(2027, 1, 4, 10, 1, tzinfo=SH))
    assert not any(MARKETS[m].is_trading_day(date(2027, 1, 1)) for m in (MarketCode.HK, MarketCode.US))


def test_holidays_are_per_market_and_unknown_years_fall_back_to_weekday():
    assert not CN.is_trading_day(date(2027, 10, 6)) and MARKETS[MarketCode.US].is_trading_day(date(2027, 10, 6))
    assert CN.is_trading_day(date(2030, 1, 2)) and not CN.is_trading_day(date(2030, 1, 5))


def test_auction_push_skips_holiday(monkeypatch, closed):
    calls = []

    async def run_phase(phase, **kw):
        calls.append(phase)
        return {"status": "ok"}

    monkeypatch.setattr(auction_plan_scheduler, "run_phase", run_phase)
    job = auction_plan_scheduler.AuctionPlanScheduler()
    asyncio.run(job._job("auction", True))
    assert calls == []
    monkeypatch.setattr(MarketDef, "is_trading_day", lambda self, day=None: True)
    asyncio.run(job._job("auction", True))
    assert calls == ["auction"]


def _agent_runs(mode, manual=False):
    s, ran = scheduler.AgentScheduler(), []

    async def fake(name):
        ran.append(name)

    s._run_agent = fake
    s.execution_modes["a"] = mode
    asyncio.run(s.trigger_now("a") if manual else s._run_scheduled("a"))
    return ran


def test_batch_agents_skip_holiday_but_manual_and_single_still_run(closed):
    assert _agent_runs("batch") == []
    assert _agent_runs("batch", manual=True) == ["a"]
    assert _agent_runs("single") == ["a"]      # 逐只模式里每只股票按自己的市场跳过


def test_batch_agents_run_on_open_day(open_day):
    assert _agent_runs("batch") == ["a"]


@pytest.mark.parametrize("cls", [breakout_validity_scheduler.BreakoutValidityScheduler, sector_valuation_scheduler.SectorValuationScheduler])
def test_daily_scans_skip_holiday(cls, closed, monkeypatch):
    job, ran = cls(), []

    async def fake():
        ran.append(1)

    job._daily_job = fake
    asyncio.run(job._scheduled_job())
    assert ran == []
    monkeypatch.setattr(MarketDef, "is_trading_day", lambda self, day=None: True)
    asyncio.run(job._scheduled_job())
    assert ran == [1]


def test_paper_notices_skip_holiday(monkeypatch, closed):
    from src.core import paper_trading_notifier as n
    ran = []

    async def fake():
        ran.append(1)

    monkeypatch.setattr(n, "send_premarket_plan", fake)
    monkeypatch.setattr(n, "send_daily_summary", fake)
    monkeypatch.setattr(paper_trading_scheduler, "run_selected_paper_formulas", lambda: ran.append(1))
    job = paper_trading_scheduler.PaperTradingScheduler()
    for run in (job._premarket_job, job._summary_job, job._screener_job):
        asyncio.run(run())
    assert ran == []
