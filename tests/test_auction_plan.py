"""竞价早盘票池：解析、分档、复核、对手盘、存取与推送。"""

import asyncio
import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core import auction_plan as core
from src.web.database import Base

BAND = [-1.0, 1.0, 5.0]


def item(code="000001", **kw):
    return {
        "code": code, "name": f"票{code}", "board": 2, "limit": 10, "cls": "2板", "role": "主线前排", "identity": "只观察", "why": "看主线",
        "band": BAND, "base": 0.4, "opens": 0, "prev_amount": 1e8, **kw,
    }


def package(**kw):
    return {
        "schema": core.SCHEMA, "source_date": "2026-12-21", "target_date": "2026-12-22",
        "state": {"label": "退潮尾声/混沌", "cap": "≤1成", "allowed": ["做新"], "tradable": 1},
        "scenarios": [
            {"name": "好", "prob": 0.4, "when": [{"metric": "breadth_pct", "op": ">=", "value": 60}], "logic": "all"},
            {"name": "差", "prob": 0.6, "when": [{"metric": "breadth_pct", "op": "<", "value": 60}], "logic": "all"},
        ],
        "main": {"name": "软件", "etf": {"code": "515230", "name": "软件"}, "front": ["000001", "000002"]},
        "rivals": [{"code": "512800", "name": "银行", "win": 9, "n": 10}],
        "pool": [item(), item("000002"), item("000003", identity="可试错")],
        "rates": {"2板": {"偏强": {"promote": 0.2, "n": 50, "ten_up": {"promote": 0.3, "n": 20}}}},
        **kw,
    }


def quote(gap, ten=None, last=None, prev=10.0):
    price = lambda p: None if p is None else round(prev * (1 + p / 100), 2)
    return {"date": "20261222", "clock": "1500", "prev_close": prev, "gap": gap, "gap_price": price(gap), "gap_amount": 5e6, "ten": ten, "ten_price": price(ten),
            "ten_amount": 4e7, "last": last, "last_price": price(last)}


@pytest.fixture
def db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    monkeypatch.setattr(core, "SessionLocal", session)
    monkeypatch.setattr(core, "fetch_breadth", lambda: {"breadth_pct": 65.0, "limit_down": 3})
    return session


def test_parse_accepts_package():
    """合格的交接包可以解析，前排里不在票池的代码会被去掉"""
    raw = package()
    raw["main"]["front"].append("999999")
    assert core.parse_handoff(json.dumps(raw))["main"]["front"] == ["000001", "000002"]


@pytest.mark.parametrize("change, message", [
    ({"schema": "x"}, "格式不对"),
    ({"pool": []}, "票池须为"),
    ({"pool": [item(), item()]}, "重复"),
    ({"pool": [item("abc")]}, "代码不对"),
    ({"pool": [item(band=[5, 1, -1])]}, "从小到大"),
    ({"pool": [item(identity="买入")]}, "身份"),
    ({"target_date": "2026-12-21"}, "晚于"),
    ({"rivals": [{"code": "&x", "name": "坏"}]}, "ETF"),
])
def test_parse_rejects_bad_package(change, message):
    """不合格的交接包给出能看懂的原因"""
    with pytest.raises(ValueError, match=message):
        core.parse_handoff(json.dumps(package(**change)))
    with pytest.raises(ValueError, match="JSON"):
        core.parse_handoff("{半截")


def test_grade_and_ten_rules():
    """竞价五档与 10:00 复核规则"""
    assert [core.grade(g, BAND, 10) for g in (10, 5, 1, -1, -1.1)] == ["一字", "强于预期", "偏强", "偏弱", "弱于预期"]
    assert core.judge_ten("弱于预期", -3, 10, True) == "放弃"
    assert core.judge_ten("一字", 10, 3.5, False) == "下调"
    assert core.judge_ten("一字", 10, 10, True) == "维持强"
    assert core.judge_ten("强于预期", 6, 7, False) == "维持强"
    assert core.judge_ten("偏强", 2, 3, False) == "转强"
    assert core.judge_ten("偏弱", 0, -1, False) == "放弃"
    assert core.at_limit(4.09, 3.72, 10) and not core.at_limit(4.08, 3.72, 10)


def test_advice_never_suggests_trading_observation_tickets():
    """只观察的票再强也不提试错；可试错的票带仓位上限"""
    result = core.analyze(package(), "open30", {c: quote(2, 4) for c in ("000001", "000002", "000003")}, {})
    by = {r["code"]: r["advice"] for r in result["rows"]}
    assert "试错" not in by["000001"] and "只观察" in by["000001"]
    assert "≤1成" in by["000003"]


def test_analyze_main_rival_and_scenario():
    """10:00 给出前排增减、对手盘差距变化、剧本落点"""
    quotes = {"000001": quote(6, 8), "000002": quote(2, 1), "515230": quote(-0.6, -1.8), "512800": quote(0.1, 0.0)}
    first = core.analyze(package(), "auction", quotes, {})
    assert first["main"]["strong"] == 2 and first["missing"] == ["票000003"]
    second = core.analyze(package(), "open30", quotes, {"auction": first}, {"breadth_pct": 65.0, "limit_down": 3})
    assert (second["main"]["strong"], second["main"]["before"]) == (1, 2)
    assert second["rival"]["change"] == "扩大" and second["scenario"]["landed"] == "好"
    assert core.analyze(package(), "open30", quotes, {})["scenario"]["landed"] is None
    title, text = core.compose_message(package(), second)
    assert "10:01" in title and "不影响个股结论" in text and "行情没取到" in text


def test_scenario_with_close_only_metric_is_not_judged():
    """条件里有盘中算不出的指标时，不判落点"""
    scenarios = [{"name": "好", "when": [{"metric": "score", "op": ">=", "value": 55}], "logic": "all"}]
    assert core.match_scenarios(scenarios, {"breadth_pct": 60})["landed"] is None


def minute_payload(stamp, data_date, rows):
    values = [""] * 40
    values[3], values[4], values[5], values[30], values[37] = "10.30", "10.00", "10.20", stamp, "120"
    return {"data": {"sz000001": {"data": {"date": data_date, "data": rows}, "qt": {"sz000001": values}}}}


def test_parse_minute_before_open_ignores_yesterday_rows():
    """9:26 分钟线还是昨天的时候，只用当天报价"""
    q = core.parse_minute(minute_payload("20261222092603", "20261221", ["0930 9.90 1 100", "1000 9.80 1 200"]), "sz000001")
    assert (q["date"], q["gap"], q["gap_amount"], q["ten"]) == ("20261222", 2.0, 1_200_000, None)


def test_parse_minute_intraday():
    """盘中能取到竞价额和 10:00"""
    q = core.parse_minute(minute_payload("20261222100105", "20261222", ["0930 10.20 1 100", "1000 10.50 9 900"]), "sz000001")
    assert (q["gap_amount"], q["ten"], q["ten_amount"], q["clock"]) == (100, 5.0, 900, "1000")


def run(*args, **kwargs):
    return asyncio.run(core.run_phase(*args, **kwargs))


def at(monkeypatch, text):
    monkeypatch.setattr(core, "now", lambda: datetime.fromisoformat(text))


def test_full_day_flow(db, monkeypatch):
    """保存→竞价→10:00→收盘，每阶段只存一次，累计统计可算"""
    at(monkeypatch, "2026-12-21T20:00:00")
    core.save_plan(json.dumps(package()), ["000002"])
    quotes = {c: quote(2, 4, 9.99) for c in ("000001", "000003")} | {"515230": quote(1, 2, 3), "512800": quote(0, 0, 0)}
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: quotes)
    with pytest.raises(ValueError, match="还没到"):
        run("auction", target_date="2026-12-22")
    for phase, clock in (("auction", "09:26"), ("open30", "10:01"), ("close", "15:05")):
        at(monkeypatch, f"2026-12-22T{clock}:00")
        assert (run(phase))["status"] == "ok"
        assert (run(phase))["status"] == "exists"
    with pytest.raises(ValueError, match="不能再改"):
        core.save_plan(json.dumps(package()), [])
    s = core.stats()
    assert s["days"] == 1 and s["grades"] == [{"name": "偏强", "n": 2, "promoted": 2, "promote_n": 2, "mean": 9.99, "after_ten": 5.76}]
    assert s["rival"]["auction"] == {"hit": 1, "n": 1}


def test_incomplete_quotes_wait_then_finish(db, monkeypatch):
    """行情不齐先等，最后一次有多少算多少；全都没有就不保存不推送"""
    at(monkeypatch, "2026-12-22T09:26:00")
    assert core.save_plan(json.dumps(package()), [])["late"] is True
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: {})
    assert (run("auction"))["status"] == "no_data"
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: {"000001": quote(2)})
    assert (run("auction", final=False))["status"] == "waiting"
    assert (run("auction"))["status"] == "ok"
    assert core.stats()["days"] == 0


def test_no_plan_is_quiet(db, monkeypatch):
    """没导入票池的日子什么都不做"""
    at(monkeypatch, "2026-12-22T09:26:00")
    assert (run("auction"))["status"] == "no_plan"


def test_ai_failure_still_pushes_rule_result(db, monkeypatch):
    """大模型出错时照常保存并推送规则结论，成功时把解读放在最前"""
    from src.web.models import AIModel, AIService, NotifyChannel

    session = db()
    session.add(AIService(id=1, name="x", base_url="http://x", api_key="k"))
    session.add(AIModel(id=1, name="m", service_id=1, model="m", is_default=True))
    session.add(NotifyChannel(name="钉钉", type="dingtalk", config={}, enabled=True, is_default=False))
    session.commit()
    at(monkeypatch, "2026-12-22T10:01:00")
    core.save_plan(json.dumps(package()), [])
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: {c: quote(2, 4, 5) for c in codes})
    sent = []

    class Notifier:
        def add_channel(self, *args):
            pass

        async def notify_with_result(self, title, content):
            sent.append((title, content))
            return {"success": True}

    class Client:
        reply: object = RuntimeError("超时")

        def __init__(self, *args):
            pass

        async def chat(self, *args, **kwargs):
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    monkeypatch.setattr(core, "NotifierManager", Notifier)
    monkeypatch.setattr(core, "AIClient", Client)
    assert run("auction")["status"] == "ok"
    Client.reply = "前排仍强。"
    assert run("open30")["status"] == "ok"
    assert len(sent) == 2 and sent[0][1].startswith("退潮尾声") and sent[1][1].startswith("前排仍强。")
    plan = session.query(core.AuctionPlan).first()
    assert core.snapshots_of(session, plan.id)["open30"].notified is True


def test_volume_reading_uses_today_pool_and_skips_sealed():
    """竞价量在票池内排大小；昨天封死的票单独解读，不参与排队"""
    pool = [item(f"00000{i}", opens=2) for i in range(1, 5)] + [item("000009", opens=0, prev_amount=3e7)]
    quotes = {f"00000{i}": dict(quote(2), gap_amount=i * 1e6) for i in range(1, 5)} | {"000009": dict(quote(9), gap_amount=4e7)}
    rows = {r["code"]: r for r in core.analyze(package(pool=pool), "auction", quotes, {})["rows"]}
    assert [rows[f"00000{i}"]["volume_level"] for i in range(1, 5)] == ["量小", "量中", "量中", "量大"]
    assert rows["000009"]["volume_level"] is None and "分歧明显加大" in rows["000009"]["read"]
    assert "容易冲高回落" in rows["000001"]["read"] and "承接较实" in rows["000004"]["read"]


def test_message_contains_volume_and_reference():
    """推送里要有竞价成交、占昨日比例、解读、历史晋级率和竞价价"""
    text = core.compose_message(package(), core.analyze(package(), "auction", {c: quote(2) for c in ("000001", "000002", "000003")}, {}))[1]
    for part in ("竞价成交 500 万", "昨日全天的 5.0%", "同类晋级 20%", "竞价价 10.20 元", "偏向延续"):
        assert part in text


def test_front_view_against_expectation():
    """前排强弱对照昨晚预期"""
    assert core.front_view(5, 6, "分歧") == "偏向延续，强于昨晚预期的分歧"
    assert core.front_view(3, 6, "分歧") == "与昨晚预期的分歧一致"
    assert core.front_view(1, 6, "分歧") == "偏向退潮，弱于昨晚预期的分歧"
    assert core.front_view(0, 0, "分歧") == ""


def test_ai_text_that_changes_a_conclusion_is_dropped():
    """2026-12-23 实例：规则说等 10:00，AI 写成直接放弃，必须弃用"""
    quotes = {"000001": quote(0), "000002": quote(-3), "000003": quote(10)}
    result = core.analyze(package(), "auction", quotes, {})
    assert not core.faithful("票000001偏弱直接放弃。", result)
    assert not core.faithful("票000001买不到。", result)
    assert core.faithful("票000002当天放弃，票000003买不到，票000001等 10 点再看。", result)
