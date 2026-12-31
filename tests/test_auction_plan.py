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


def test_push_uses_rule_text_and_any_enabled_channel(db, monkeypatch):
    """推送只含规则文案；没设默认渠道时用全部已启用渠道"""
    from src.web.models import NotifyChannel

    session = db()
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

    monkeypatch.setattr(core, "NotifierManager", Notifier)
    assert run("auction")["status"] == run("open30")["status"] == "ok"
    snaps = core.snapshots_of(session, session.query(core.AuctionPlan).first().id)
    assert [c for _, c in sent] == [snaps["auction"].message, snaps["open30"].message]
    assert snaps["open30"].notified is True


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
    for part in ("竞价成交 500 万", "昨日全天的 5.0%", "同类晋级 20%", "竞价价 10.20 元"):
        assert part in text


def test_front_reports_count_and_expectation_only():
    """主线只报几只强和昨晚预期，不推断延续或退潮"""
    raw = package()
    raw["main"]["expect"] = "分歧"
    text = core.compose_message(raw, core.analyze(raw, "auction", {c: quote(2) for c in ("000001", "000002")}, {}))[1]
    assert "前排 2 只里 2 只偏强以上，昨晚预期分歧" in text and "偏向" not in text


# ---------- 按打法的判断（2026-12-31） ----------


def board_line(code, name="票", prev=10.0, price=11.0, open_=11.0, bid=11.0, lots=100000, ask=0, limit=11.0, day="20261222"):
    f = [""] * 60
    f[1], f[2], f[3], f[4], f[5], f[9], f[10], f[20], f[30], f[47] = name, code, str(price), str(prev), str(open_), str(bid), str(lots), str(ask), day + "092600", str(limit)
    return f'v_sz{code}="' + "~".join(f) + '"'


def play_package(**kw):
    return package(
        pool=[item("000001", plays=["补涨"], themes=["算力"], anchor={"code": "000009", "name": "老龙头", "play": "补涨"}), item("000002", plays=["做高"], themes=["数据安全"]), item("000003")],
        scan={"themes": ["数据安全", "算力"], "counts": [8, 3], "codes": {
            "000011": [10000, [0], 0], "000012": [10000, [0, 1], 1], "000013": [10000, [1], 0], "000014": [10000, [1], 0]}},
        holdings=[{"code": "000021", "name": "拿着", "play": "做高", "buy": "2026-12-18", "price": 9.0, "close": 10.0, "gain": 11.1, "rule": "今天收盘没涨停就卖"}],
        **kw,
    )


BOARD = core.parse_board(";".join([
    board_line("000011", "甲"), board_line("000012", "乙", lots=50000), board_line("000013", "没封住", ask=300), board_line("000014", "普通", price=10.2, open_=10.2, bid=10.1),
    board_line("000009", "老龙头", price=9.8, open_=9.8), board_line("000021", "拿着", price=10.3), "v_pv_none_match=\"1\"",
]))


def test_new_seals_group_by_theme_and_ignore_unsealed():
    """封死要买一在涨停价且没有卖单；一只票只写在封死最多的题材里；有两只且至少一只按原因认的才写加强"""
    got = core.new_seals(play_package(), BOARD)
    assert [(g["theme"], [r["name"] for r in g["rows"]], g["stronger"], g["mine"]) for g in got["groups"]] == [("数据安全", ["甲", "乙"], True, ["票000001", "票000002"])]
    assert got["groups"][0]["rows"][0]["seal"] == 11.0 * 100000 * 100
    assert got["groups"][0]["rows"][0]["ratio"] == 110
    assert got["groups"][0]["also"] == [{"theme": "算力", "before": 3}]  # 乙也沾算力，昨天就有 3 只涨停
    assert [r["name"] for r in got["loose"]] == ["没封住"]
    only_about = {"000012": BOARD["000012"]}
    assert core.new_seals(play_package(), only_about)["groups"][0]["stronger"] is False


@pytest.mark.parametrize("price, want", [(11.0, "买不到"), (10.6, "不追"), (10.59, "会登记，开盘价 10.59"), (9.0, "会登记"), (None, "没取到")])
def test_register_follows_settlement(price, want):
    """登记结果和复盘结算同一套规则：开盘涨停买不到，高开 6% 以上不追，低开也照样登记"""
    assert want in core.register_text(None if price is None else 0.0, price, 10.0, 10)


def test_old_package_has_no_play_section():
    """旧交接包照原来的走"""
    payload = core.parse_handoff(json.dumps(package()))
    rows = core.analyze(payload, "auction", {}, {})["rows"]
    assert core.by_play(payload, "auction", rows, {}, {}, {}) is None


@pytest.mark.parametrize("scan", [{"themes": ["甲"], "counts": [], "codes": {}}, {"themes": ["甲"], "counts": [1], "codes": {"x": [1, [0], 0]}}, {"themes": ["甲"], "counts": [1], "codes": {"000001": [1, [3], 0]}}])
def test_bad_scan_rejected(scan):
    with pytest.raises(ValueError, match="题材名单"):
        core.parse_handoff(json.dumps({**package(), "scan": scan}))


def test_play_flow_stores_preview_but_keeps_old_push(db, monkeypatch):
    """竞价存下板块信号与新文案；开关没开时推送仍是旧文案；页面拿不到几千只的名单"""
    clock = {"now": datetime(2026, 12, 22, 9, 20)}
    monkeypatch.setattr(core, "now", lambda: clock["now"])
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: {c: {**quote(2.0, 3.0, 4.0), "early": 1.0, "early_price": 10.1} for c in codes})
    asked = []
    monkeypatch.setattr(core, "fetch_board", lambda codes, day: asked.append(list(codes)) or {c: BOARD[c] for c in codes if c in BOARD})
    sent = []

    async def push(title, content):
        sent.append(content)
        return True, ""

    monkeypatch.setattr(core, "push", push)
    plan = core.save_plan(json.dumps(play_package()), [])
    assert "scan" not in plan["payload"]
    clock["now"] = datetime(2026, 12, 22, 9, 26)
    assert asyncio.run(core.run_phase("auction"))["status"] == "ok"
    s = db()
    first = s.query(core.AuctionSnapshot).one().result["plays"]
    assert "数据安全（昨天 8 只涨停）可能加强，也沾算力（昨天 3 只）：甲 封单 1.10 亿" in first["message"]
    assert "补涨｜票000001 +2.0%：会登记，开盘价 10.20" in first["message"] and "老龙头老龙头 -2.0%" in first["message"]
    assert "还拿着的票" in first["message"] and "当天放弃" not in first["message"]
    assert "板块（新票竞价封死）" not in sent[0]
    clock["now"] = datetime(2026, 12, 22, 9, 41)
    assert asyncio.run(core.run_phase("open10"))["status"] == "ok"
    assert "补涨｜票000001 +1.0%：比开盘价 -1.0%；老龙头老龙头 -2.0%" in sent[1] and "现在还封着 2 只" in sent[1]
    early = s.query(core.AuctionSnapshot).filter_by(phase="open10").one().result
    assert [r["early"] for r in early["rows"]] == [1.0, 1.0, 1.0] and early["plays"]["signals"]["groups"][0]["still"] == 2
    clock["now"] = datetime(2026, 12, 22, 10, 1)
    assert asyncio.run(core.run_phase("open30"))["status"] == "ok"
    assert set(asked[1]) == set(asked[2]) == {"000009", "000021", "000011", "000012"}  # 开盘后只复查封死过的，不再扫全市场
    second = s.query(core.AuctionSnapshot).filter_by(phase="open30").one().result["plays"]
    assert second["signals"]["groups"][0]["still"] == 2
    assert "板块（新票竞价封死）" not in sent[2]  # 10:01 还是旧文案
    clock["now"] = datetime(2026, 12, 22, 15, 5)
    asyncio.run(core.run_phase("close"))
    assert len(sent) == 4 and "已登记，开盘价 10.20，比开盘价 +2.0%" in sent[3] and "收盘还封着 2 只" in sent[3]  # 四个时段都发
    assert core.stats()["early"] == {"open10": {"hit": 0, "n": 3}, "open30": {"hit": 3, "n": 3}}  # 9:40 低于开盘价、收盘高于，算没看对
    assert core.stats()["plays"] == [{"play": "做高", "grade": "偏强", "n": 1, "mean": 1.96}, {"play": "补涨", "grade": "偏强", "n": 1, "mean": 1.96}]
    s.close()


def test_early_view_only_compares_with_open():
    """9:40 只写比开盘价高低和封没封住，不给强弱结论"""
    q = {"000001": {**quote(2.0), "early": 10.0, "early_price": 11.0}, "000002": {**quote(2.0), "early": 1.0, "early_price": 10.1}}
    got = core.analyze_early(play_package(), q)
    assert [(r["early"], r["sealed"]) for r in got["rows"]] == [(10.0, True), (1.0, False), (None, None)]
    assert got["missing"] == ["票000003"] and all("advice" not in r and "result" not in r for r in got["rows"])


def test_missing_minute_quotes_filled_from_board(monkeypatch):
    """分时接口被限流时用批量报价补当时的价格；补做时不补"""
    asked = []
    monkeypatch.setattr(core, "fetch_board", lambda codes, day: asked.append(codes) or {c: BOARD[c] for c in codes if c in BOARD})
    have = {"000001": quote(1.0)}
    got = core.fill_quotes(have, ["000001", "000014"], "open10", "2026-12-22", datetime(2026, 12, 22, 9, 41))
    assert asked == [["000014"]] and got["000001"] is have["000001"]
    assert (got["000014"]["gap"], got["000014"]["early"], got["000014"]["ten"], got["000014"]["last"]) == (2.0, 2.0, None, None)
    assert core.fill_quotes(have, ["000014"], "open10", "2026-12-22", datetime(2026, 12, 22, 11, 0)) is have
    assert core.fill_quotes({}, ["000014"], "close", "2026-12-22", datetime(2026, 12, 22, 15, 5))["000014"]["last"] == 2.0


def test_late_run_does_not_pretend_auction_seal(db, monkeypatch):
    """9:30 以后补做竞价，买一已经不是竞价封单，不判断板块"""
    calls = []
    monkeypatch.setattr(core, "fetch_board", lambda codes, day: calls.append(codes) or {})
    board, note = core._play_board(play_package(), "auction", {}, "2026-12-22", datetime(2026, 12, 22, 9, 31))
    assert board == {} and "拿不到竞价封单" in note and not calls
    for phase, late in (("open10", (9, 55)), ("open30", (14, 0))):  # 早盘补做同样不拿现在的报价冒充当时的
        assert core._play_board(play_package(), phase, {}, "2026-12-22", datetime(2026, 12, 22, *late))[0] == {} and not calls
    board, note = core._play_board(play_package(), "auction", {}, "2026-12-22", datetime(2026, 12, 22, 9, 26))
    assert "只取到 0／4" in note


def test_old_package_early_phase_has_no_message(db, monkeypatch):
    """旧交接包没有打法：9:40 照常存数，不发空消息；收盘用旧文案"""
    clock = {"now": datetime(2026, 12, 22, 9, 20)}
    monkeypatch.setattr(core, "now", lambda: clock["now"])
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: {c: {**quote(2.0, 3.0, 4.0), "early": 1.0, "early_price": 10.1} for c in codes})
    sent = []

    async def push(title, content):
        sent.append(content)
        return True, ""

    monkeypatch.setattr(core, "push", push)
    core.save_plan(json.dumps(package()), [])
    clock["now"] = datetime(2026, 12, 22, 9, 41)
    assert asyncio.run(core.run_phase("open10"))["status"] == "ok" and sent == []
    clock["now"] = datetime(2026, 12, 22, 15, 5)
    asyncio.run(core.run_phase("close"))
    assert "逐票结果" in sent[0]


@pytest.mark.parametrize("phase, ratio, above, sealed, thin, want", [
    ("open10", 60, True, False, False, "封板机会较高"), ("open10", 60, False, False, False, "封板机会较高"), ("open10", 20, True, False, False, "很难封住"),
    ("open10", 40, True, False, False, None), ("open30", 90, True, False, False, "多数能守住"), ("open30", 40, True, False, False, "守住的也少一些"),
    ("open30", 90, False, False, False, None), ("open30", 90, True, True, False, None), ("open10", 300, True, False, True, "不比大小"),
])
def test_volume_hint_only_says_what_data_supports(phase, ratio, above, sealed, thin, want):
    """中间档、已封住、10:00 不高于开盘价：只写百分比"""
    text = core.volume_hint(phase, ratio, above, sealed, thin)
    assert text.startswith(f"成交已到昨天的 {ratio}%")
    assert (want in text) if want else text == f"成交已到昨天的 {ratio}%"
    assert core.volume_hint(phase, None, above, sealed, thin) == ""
    if not thin:
        assert core.volume_hint(phase, ratio, above, sealed, thin, limit_up=False) == f"成交已到昨天的 {ratio}%"  # 昨天没涨停的没验过


def test_volume_hint_reaches_messages():
    """9:40 用新文案、10:01 用旧文案，都带上量的提示"""
    payload = play_package()
    q = {p["code"]: {**quote(2.0, 3.0), "early": 3.0, "early_price": 10.3, "early_amount": 6e7, "ten_amount": 9e7} for p in payload["pool"]}
    for p in payload["pool"]:
        p.update(opens=2, prev_amount=1e8)
    early = core.analyze_early(payload, q)
    early["plays"] = core.by_play(payload, "open10", early["rows"], q, {}, {})
    assert "成交已到昨天的 60%，量大，封板机会较高" in core.compose_play_message(payload, early)[1]
    ten = core.analyze(payload, "open30", q, {})
    text = core.compose_message(payload, ten)[1]
    assert "成交已到昨天的 90%，量大，多数能守住" in text and "半小时成交为" not in text


@pytest.mark.parametrize("value, gap, sealed, want", [(3.0, 1.0, False, "已转强"), (2.9, 1.0, False, "还没转强"), (4.0, 5.0, False, "还没转强"), (10.0, 10.0, True, "已转强"), (None, 1.0, False, None)])
def test_turned_rule(value, gap, sealed, want):
    """涨 3% 以上且高于开盘价，或已封住才算转强；不是分歧票的不判"""
    assert core.turned({"diverge": True}, value, gap, sealed) == want
    assert core.turned({}, value, gap, sealed) is None


def test_diverge_tickets_listed_apart_in_all_four_messages(db, monkeypatch):
    """分歧票四个时段都单列，旧文案里不重复；收盘后累计转强与没转强"""
    clock = {"now": datetime(2026, 12, 22, 9, 20)}
    monkeypatch.setattr(core, "now", lambda: clock["now"])
    monkeypatch.setattr(core, "fetch_quotes", lambda codes, day: {c: {**quote(1.0, 5.0, 6.0), "early": 4.0, "early_price": 10.4} for c in codes})
    monkeypatch.setattr(core, "fetch_board", lambda codes, day: {})
    sent = []

    async def push(title, content):
        sent.append(content)
        return True, ""

    monkeypatch.setattr(core, "push", push)
    raw = play_package()
    raw["pool"].append(item("000005", board=0, band=None, plays=["新方向·分歧"], diverge=True, themes=["数据安全"]))
    core.save_plan(json.dumps(raw), [])
    for phase, at in (("auction", (9, 26)), ("open10", (9, 41)), ("open30", (10, 1)), ("close", (15, 5))):
        clock["now"] = datetime(2026, 12, 22, *at)
        assert asyncio.run(core.run_phase(phase))["status"] == "ok"
    assert len(sent) == 4 and all(m.count("票000005") == 1 and core.DIVERGE_HEAD in m for m in sent)
    assert "新方向·分歧｜票000005 +1.0%：会登记，开盘价 10.10" in sent[0]
    assert "新方向·分歧｜票000005 +4.0%：已转强；比开盘价 +3.0%" in sent[1] and "已转强" in sent[2]
    assert core.stats()["turn"] == [{"name": "已转强", "n": 1, "mean": 1.92}]
