"""竞价早盘分析：导入前一晚的票池交接包，9:26 与 10:01 两次对照预期，收盘结算。

结论与文案全部由固定规则给出，不用大模型：2026-12-23 实盘中它改错过结论、加过无依据的评价，已按用户要求去掉。
对手盘只展示强弱：2026-12-22 回测未通过，不参与个股结论。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from src.core.market_mood import fetch_market_activity
from src.core.notifier import NotifierManager
from src.web.database import SessionLocal
from src.web.models import AuctionPlan, AuctionSnapshot, NotifyChannel

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "panwatch-handoff/1"
MAX_POOL = 30
TURN_PCT = 3.0  # 分歧票算转强：涨 3% 以上且高于开盘价，或已封住（2026-12-31 试算时先定的，没调过）
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
BOARD_URL = "https://qt.gtimg.cn/q="
BOARD_BATCH = 800  # 一次多取，少发请求：全市场只要 6 次，免得被腾讯限流
CHASE = 6.0  # 高开 6% 以上记"不追"，与复盘结算一致
BOARD_LIVE = {"auction": ("0925", "0930"), "open10": ("0940", "0950"), "open30": ("1000", "1011"), "close": ("1500", "2400")}  # 报价只在这段时间里算当时的
PUSH_BY_PLAY = False  # 9:26、10:01 换成按打法的新文案：核对过竞价封单再打开（2026-12-31 用户定）
VOLUME_EDGES = {"open10": (32, 53), "open30": (52, 84)}  # 到当时的成交占昨天全天 %，2026 年抽样 900 笔的三分位
PLAY_ONLY = ("open10", "close")  # 这两次本来没有推送，直接用新文案（2026-12-31 用户定：四个时段都发）
PHASES = {"auction": "9:26 竞价", "open10": "9:40 早盘", "open30": "10:01 早盘", "close": "收盘结算"}
READY_AT = {"auction": "0925", "open10": "0940", "open30": "1000", "close": "1500"}
IDENTITIES = ("可试错", "风向标", "只观察")
THIN_AMOUNT = 1e8  # 昨日零开板且成交不到 1 亿：竞价量占比没有可比性
STRONG_GRADES = ("一字", "强于预期", "偏强")
STRONG_RESULTS = ("维持强", "转强")
OPS: dict[str, Callable[[float, float], bool]] = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
}


def now() -> datetime:
    return datetime.now(SHANGHAI).replace(tzinfo=None)


# ---------- 交接包 ----------


def _number(value: Any, label: str, *, optional: bool = False) -> float | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label}须为数字")
    return float(value)


def parse_handoff(text: str) -> dict:
    """解析并校验交接包；不合格时抛 ValueError，信息可直接给用户看。"""
    try:
        raw = json.loads((text or "").strip())
    except json.JSONDecodeError as exc:
        raise ValueError("交接包不是完整的 JSON，请复制整个文件的内容") from exc
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise ValueError(f"交接包格式不对，应为 {SCHEMA}")
    try:
        source, target = date.fromisoformat(raw["source_date"]), date.fromisoformat(raw["target_date"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("交接包缺少有效的复盘日期或目标日期") from exc
    if target <= source:
        raise ValueError("目标日期须晚于复盘日期")
    pool = raw.get("pool")
    if not isinstance(pool, list) or not 1 <= len(pool) <= MAX_POOL:
        raise ValueError(f"票池须为 1–{MAX_POOL} 只")
    seen: set[str] = set()
    for item in pool:
        if not isinstance(item, dict):
            raise ValueError("票池里有无法识别的条目")
        code = str(item.get("code") or "")
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError(f"票池代码不对：{code or '空'}")
        if code in seen:
            raise ValueError(f"票池代码重复：{code}")
        seen.add(code)
        if not item.get("name") or not item.get("why") or item.get("identity") not in IDENTITIES:
            raise ValueError(f"{code} 缺名称、理由，或身份不是 {'／'.join(IDENTITIES)}")
        if _number(item.get("limit"), f"{code} 涨跌幅限制") not in (5, 10, 20, 30):
            raise ValueError(f"{code} 涨跌幅限制不对")
        band = item.get("band")
        if band is not None:
            if not isinstance(band, list) or len(band) != 3:
                raise ValueError(f"{code} 竞价分档线须为 3 个数")
            values = [_number(v, f"{code} 竞价分档线") for v in band]
            if values != sorted(values):
                raise ValueError(f"{code} 竞价分档线须从小到大")
        for key in ("base", "prev_amount", "board", "opens"):
            _number(item.get(key), f"{code} {key}", optional=True)
    state, main = raw.get("state"), raw.get("main")
    if not isinstance(state, dict) or not state.get("label") or not state.get("cap"):
        raise ValueError("交接包缺少大盘开关（状态与仓位上限）")
    if not isinstance(main, dict):
        raise ValueError("交接包缺少主线")
    codes = [main["etf"]["code"]] if main.get("etf") else []
    codes += [r.get("code") for r in raw.get("rivals") or []]
    if any(not re.fullmatch(r"\d{6}", str(c or "")) for c in codes):
        raise ValueError("主线或对手盘的 ETF 代码不对")
    for scenario in raw.get("scenarios") or []:
        for w in scenario.get("when") or []:
            if w.get("op") not in OPS:
                raise ValueError(f"剧本「{scenario.get('name')}」的条件无法识别")
            _number(w.get("value"), f"剧本「{scenario.get('name')}」阈值")
    raw["rivals"] = raw.get("rivals") or []
    raw["scenarios"] = raw.get("scenarios") or []
    _check_extras(raw)
    main["front"] = [c for c in main.get("front") or [] if c in seen]
    return raw


def _check_extras(raw: dict) -> None:
    """按打法的补充项（2026-12-31 起）：题材名单、还拿着的票。旧交接包没有，照常可用。"""
    scan = raw.get("scan")
    if scan is not None:
        themes, codes = scan.get("themes"), scan.get("codes")
        if not isinstance(themes, list) or not isinstance(codes, dict) or len(scan.get("counts") or []) != len(themes):
            raise ValueError("交接包的题材名单不完整")
        for code, value in codes.items():
            if not re.fullmatch(r"\d{6}", code) or len(value) != 3 or any(not 0 <= i < len(themes) for i in value[1]):
                raise ValueError(f"题材名单里 {code} 的内容不对")
    raw["holdings"] = raw.get("holdings") or []
    codes = [h.get("code") for h in raw["holdings"]] + [p["anchor"].get("code") for p in raw["pool"] if p.get("anchor")]
    if any(not re.fullmatch(r"\d{6}", str(c or "")) for c in codes):
        raise ValueError("还拿着的票或老龙头的代码不对")


def remove_codes(payload: dict, codes: list[str]) -> dict:
    drop = set(codes)
    pool = [p for p in payload["pool"] if p["code"] not in drop]
    if not pool:
        raise ValueError("票池不能全部删掉")
    main = dict(payload["main"], front=[c for c in payload["main"]["front"] if c not in drop])
    state = dict(payload["state"], tradable=sum(p["identity"] == "可试错" for p in pool))
    return dict(payload, pool=pool, main=main, state=state)


# ---------- 行情 ----------


def symbol_of(code: str) -> str:
    if code[0] in "56" or code.startswith("9"):
        return "sh" + code
    return "sz" + code


def parse_minute(payload: dict, symbol: str) -> dict:
    """腾讯当日分钟线 → 昨收、竞价、10:00、最新价及对应累计成交额。"""
    node = payload["data"][symbol]
    quote = node["qt"][symbol]
    stamp = str(quote[30])  # 报价时间 YYYYMMDDHHMMSS；9:30 前分钟线可能还停在上一交易日
    rows = {}
    if str(node["data"].get("date")) == stamp[:8]:
        for line in node["data"].get("data") or []:
            parts = line.split()
            if len(parts) >= 4:
                rows[parts[0]] = (float(parts[1]), float(parts[3]))
    prev_close, opened = float(quote[4]), float(quote[5])
    if prev_close <= 0:
        raise ValueError("昨收无效")
    pct = lambda price: round((price / prev_close - 1) * 100, 2)
    first, early, ten = rows.get("0930"), rows.get("0940"), rows.get("1000")
    last_key = max(rows) if rows else None
    return {
        "date": stamp[:8],
        "clock": last_key,
        "prev_close": prev_close,
        "gap": pct(opened) if opened > 0 else None,
        "gap_price": opened if opened > 0 else None,
        "gap_amount": first[1] if first else float(quote[37]) * 10_000 if "0925" <= stamp[8:12] < "0930" else None,
        "early": pct(early[0]) if early else None,
        "early_price": early[0] if early else None,
        "early_amount": early[1] if early else None,
        "ten": pct(ten[0]) if ten else None,
        "ten_price": ten[0] if ten else None,
        "ten_amount": ten[1] if ten else None,
        "last": pct(rows[last_key][0]) if last_key else None,
        "last_price": rows[last_key][0] if last_key else None,
    }


def fetch_quotes(codes: list[str], target_date: str) -> dict[str, dict]:
    """只取票池和对手盘 ETF；单只失败或日期不是当天就缺这一只。"""

    def one(code: str) -> tuple[str, dict | None]:
        symbol = symbol_of(code)
        for attempt in range(2):
            try:
                resp = client.get(MINUTE_URL, params={"code": symbol})
                resp.raise_for_status()
                quote = parse_minute(resp.json(), symbol)
                return code, quote if quote["date"] == target_date.replace("-", "") else None
            except Exception as exc:  # noqa: BLE001 - 单只失败不影响其他票
                if attempt:
                    logger.warning("[竞价] %s 行情获取失败: %s", code, exc)
                else:
                    time.sleep(0.5)
        return code, None

    with httpx.Client(timeout=8) as client, ThreadPoolExecutor(4) as executor:
        return {code: q for code, q in executor.map(one, dict.fromkeys(codes)) if q}


def parse_board(text: str) -> dict[str, dict]:
    """腾讯批量报价 → 现价、开盘、涨停价、买一和卖一。成交量单位为手。"""
    out = {}
    for line in text.split(";"):
        f = line.split('"')[1].split("~") if line.count('"') >= 2 else []
        if len(f) < 49 or not f[4] or float(f[4]) <= 0:
            continue
        number = lambda i: float(f[i] or 0)
        out[f[2]] = {
            "name": f[1], "date": f[30][:8], "prev_close": number(4), "price": number(3), "open": number(5),
            "bid": number(9), "bid_amount": number(9) * number(10) * 100, "ask_lots": number(20), "limit_up": number(47),
            "clock": f[30][8:12], "amount": number(37) * 1e4,
        }
    return out


def fetch_board(codes: list[str], target_date: str) -> dict[str, dict]:
    """批量取报价；一批失败只缺这一批。日期不是当天的（停牌或接口没更新）不要。"""
    codes = list(dict.fromkeys(codes))
    batches = [codes[i:i + BOARD_BATCH] for i in range(0, len(codes), BOARD_BATCH)]

    def one(batch: list[str]) -> dict[str, dict]:
        for attempt in range(2):
            try:
                resp = client.get(BOARD_URL + ",".join(map(symbol_of, batch)))
                resp.raise_for_status()
                return parse_board(resp.content.decode("gbk", "ignore"))
            except Exception as exc:  # noqa: BLE001 - 单批失败不影响其他票
                if attempt:
                    logger.warning("[竞价] 批量报价失败 %s…: %s", batch[0], exc)
                else:
                    time.sleep(0.3)
        return {}

    out: dict[str, dict] = {}
    with httpx.Client(timeout=8) as client:
        for batch in batches:
            out.update(one(batch))
    return {c: q for c, q in out.items() if q["date"] == target_date.replace("-", "")}


def fill_quotes(quotes: dict[str, dict], codes: list[str], phase: str, day: str, current: datetime) -> dict[str, dict]:
    """分时接口取不到的票，用批量报价补当时的价格；不是当时就不补。"""
    start, end = BOARD_LIVE[phase]
    missing = [c for c in codes if c not in quotes]
    if not missing or day != current.date().isoformat() or not start <= current.strftime("%H%M") < end:
        return quotes
    out = dict(quotes)
    for code, q in fetch_board(missing, day).items():
        if q["open"] <= 0 or q["price"] <= 0:
            continue
        pct = lambda price: round((price / q["prev_close"] - 1) * 100, 2)
        row = {"date": q["date"], "clock": q["clock"], "prev_close": q["prev_close"], "gap": pct(q["open"]), "gap_price": q["open"],
               "gap_amount": q["amount"] if phase == "auction" else None}
        for key, at in (("early", "open10"), ("ten", "open30"), ("last", "close")):
            row[key], row[f"{key}_price"] = (pct(q["price"]), q["price"]) if phase == at else (None, None)
        row["ten_amount"] = q["amount"] if phase == "open30" else None
        row["early_amount"] = q["amount"] if phase == "open10" else None
        out[code] = row
    return out


def fetch_breadth() -> dict | None:
    """全市场上涨占比与跌停家数；取不到返回 None，不影响个股结论。"""
    try:
        data = fetch_market_activity()
        up, down, flat = data.get("up_count"), data.get("down_count"), data.get("flat_count") or 0
        if not up or not down:
            return None
        return {
            "breadth_pct": round(up / (up + down + flat) * 100, 1),
            "limit_down": data.get("limit_down_count"),
            "stat_date": data.get("stat_date"),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("[竞价] 全市场涨跌家数获取失败: %s", exc)
        return None


# ---------- 规则 ----------


def grade(gap: float | None, band: list[float] | None, limit: float) -> str | None:
    """竞价涨幅按同身位历史分位分五档，与复盘脚本 nextday.grade 一致。"""
    if gap is None or not band:
        return None
    if gap >= limit * 0.985:
        return "一字"
    weak, middle, strong = band
    if gap >= strong:
        return "强于预期"
    if gap >= middle:
        return "偏强"
    return "偏弱" if gap >= weak else "弱于预期"


def at_limit(price: float | None, prev_close: float, limit: float) -> bool:
    return price is not None and price >= round(prev_close * (1 + limit / 100) + 1e-9, 2) - 0.001


def judge_ten(g: str | None, gap: float, ten: float, sealed: bool) -> str:
    """10:00 复核：弱于预期不改判；封住或不低于竞价价为强；低于竞价价下调。"""
    if g == "弱于预期":
        return "放弃"
    if g is None:
        return "转强" if sealed or ten > gap else "转弱"
    if g in ("一字", "强于预期"):
        return "维持强" if sealed or (ten >= gap and g != "一字") else "下调"
    if sealed or ten >= gap:
        return "转强"
    return "放弃" if g == "偏弱" else "下调"


def advice(item: dict, phase: str, g: str | None, result: str | None, cap: str) -> str:
    """条件式应对；只有许可内的"可试错"票才谈试错，其余一律只观察。"""
    trial = item["identity"] == "可试错"
    if phase == "auction":
        if g is None:
            return "没有分档参考，等 10:00 再看"
        text = {
            "一字": "买不到，不算机会",
            "强于预期": "认可强势，不追；看 10:00 能否守住",
            "偏强": "等 10:00，高于竞价价才算转强",
            "偏弱": "等 10:00，低于竞价价就放弃",
            "弱于预期": "当天放弃，反抽不改判",
        }[g]
        return text if trial or g in ("弱于预期", "一字") else text + "；只观察"
    if result in STRONG_RESULTS:
        return f"符合试错条件，仓位不超过 {cap}；涨幅 6% 以上不追" if trial else "强势得到确认，只观察"
    if result == "放弃":
        return "当天放弃，反抽不改判"
    return "强势没有延续，不新开" if trial else "强势没有延续，只观察"


def volume_levels(rows: list[dict]) -> dict[str, str]:
    """竞价量在今天票池里的相对大小；昨日封死、成交不到 1 亿的不参与排队。只作解读，不改结论。"""
    ranked = sorted((r for r in rows if r["volume_ratio"] is not None and not r["volume_note"]), key=lambda r: r["volume_ratio"])
    if len(ranked) < 3:
        return {}
    edge = max(1, len(ranked) // 3)
    names = ["量小"] * edge + ["量中"] * (len(ranked) - 2 * edge) + ["量大"] * edge
    return {r["code"]: name for r, name in zip(ranked, names)}


def read_auction(row: dict) -> str:
    """量价合起来的一句解读（经验说法，未校准）。"""
    g, level, ratio = row["grade"], row.get("volume_level"), row["volume_ratio"]
    if g is None or ratio is None:
        return ""
    strong = g in STRONG_GRADES
    if row["volume_note"]:
        if ratio >= 100:
            return "昨天封死没怎么成交，今天竞价就放量" + ("，仍一字，但有人在卖" if g == "一字" else "且没封住，分歧明显加大")
        return "昨天封死、基数小，竞价量不大" + ("，封得还稳" if g == "一字" else "，先看开盘承接" if strong else "，跟风资金没来")
    if g == "一字":
        return {"量大": "一字但竞价换手偏多，有人借机卖", "量小": "一字且量小，筹码锁得稳"}.get(level or "", "一字，量能一般")
    if strong:
        return {"量大": "高开有量，承接较实", "量小": "高开但量小，容易冲高回落"}.get(level or "", "高开，量能一般")
    return {"量大": "低开还放量，抛压重", "量小": "低开缩量，卖的不多但也没人接"}.get(level or "", "开得弱，量能一般")


def _rate(payload: dict, item: dict, g: str | None, key: str | None = None) -> dict | None:
    cell = ((payload.get("rates") or {}).get(item.get("cls") or "") or {}).get(g or "")
    if key and cell:
        cell = cell.get(key)
    return {"promote": cell["promote"], "n": cell["n"]} if cell else None


def _spread(payload: dict, quotes: dict, key: str) -> dict | None:
    etf, rivals = payload["main"].get("etf"), payload["rivals"]
    if not etf or not rivals:
        return None
    main = (quotes.get(etf["code"]) or {}).get(key)
    values = [quotes[r["code"]][key] for r in rivals if quotes.get(r["code"], {}).get(key) is not None]
    if main is None or not values:
        return None
    rival = round(sum(values) / len(values), 2)
    return {
        "main_name": etf["name"],
        "rival_name": "／".join(r["name"] for r in rivals if quotes.get(r["code"], {}).get(key) is not None),
        "main": main,
        "rival": rival,
        "spread": round(main - rival, 2),
    }


def _pattern(spread: dict) -> str:
    word = lambda v: "强" if v > 0.1 else "弱" if v < -0.1 else "平"
    return f"顺{word(spread['main'])}逆{word(spread['rival'])}"


def _spread_change(before: float, after: float) -> str:
    if before * after < 0:
        return "反转"
    change = abs(after) - abs(before)
    return "基本不变" if abs(change) < 0.1 else "扩大" if change > 0 else "收窄"


def match_scenarios(scenarios: list[dict], facts: dict | None) -> dict:
    """10:00 对照大盘剧本；条件里有盘中算不出的指标就不判。"""
    if not facts:
        return {"landed": None, "note": "全市场涨跌家数没取到，收盘再核对"}
    names, unknown = [], False
    for s in scenarios:
        checks = []
        for w in s.get("when") or []:
            value = facts.get(w["metric"])
            checks.append(None if value is None else OPS[w["op"]](value, w["value"]))
        ok = any(c for c in checks) if s.get("logic") == "any" else bool(checks) and all(checks)
        if ok:
            names.append(s["name"])
        elif None in checks:
            unknown = True
    if len(names) == 1:
        return {"landed": names[0], "note": f"上涨占比 {facts['breadth_pct']:.0f}%"}
    return {"landed": None, "note": "条件含收盘才有的指标，收盘再核对" if unknown else f"上涨占比 {facts['breadth_pct']:.0f}%，不在任何剧本里"}


def sealed_now(q: dict | None) -> bool:
    """封死：现价就是涨停价，买一挂在涨停价上，没有卖单。"""
    return bool(q) and q["limit_up"] > 0 and q["price"] >= q["limit_up"] - 0.001 and q["bid"] >= q["limit_up"] - 0.001 and q["bid_amount"] > 0 and not q["ask_lots"]


def new_seals(payload: dict, board: dict[str, dict]) -> dict:
    """昨天没涨停、今天竞价封死的新票，按题材归拢。只说明板块，不改票池和登记。"""
    scan = payload["scan"]
    sealed, loose = [], []
    for code, (prev_wan, themes, about) in scan["codes"].items():
        q = board.get(code)
        if not q or q["open"] < q["limit_up"] - 0.001 or q["limit_up"] <= 0:
            continue
        row = {
            "code": code, "name": q["name"], "gap": round((q["open"] / q["prev_close"] - 1) * 100, 1), "about": bool(about),
            "seal": q["bid_amount"] if sealed_now(q) else None, "ratio": round(q["bid_amount"] / (prev_wan * 1e4) * 100) if prev_wan and sealed_now(q) else None,
            "themes": [scan["themes"][i] for i in themes],
        }
        if row["seal"]:
            sealed.append(row)
        else:
            loose.append({**row, "bid_amount": q["bid_amount"], "ask_lots": q["ask_lots"]})  # 开在涨停价但没封住，留着核对
    counts, left, groups = dict(zip(scan["themes"], scan["counts"])), {r["code"]: r for r in sealed}, []
    mine = [p for p in payload["pool"] if p.get("plays")]
    while left:  # 一只票常属于几个题材：每次取封死最多的题材，票只写一次
        by: dict[str, list[dict]] = {}
        for r in left.values():
            for t in r["themes"]:
                by.setdefault(t, []).append(r)
        name = max(by, key=lambda t: (sum(not r["about"] for r in by[t]) > 0, len(by[t]), counts[t], t))
        rows = sorted(by[name], key=lambda r: (r["about"], -r["seal"]))
        also = sorted({t for r in rows for t in r["themes"] if t != name and counts[t] >= 3}, key=lambda t: (-counts[t], t))
        groups.append({
            "theme": name, "before": counts[name], "rows": rows,
            "also": [{"theme": t, "before": counts[t]} for t in also[:2]],  # 一只票常沾几个题材，把昨天就热的也写出来
            "stronger": len(rows) >= 2 and not rows[0]["about"],  # 两只以上且至少一只是按涨停原因认的，才写"可能加强"
            "mine": [p["name"] for p in mine if {name, *also[:2]} & set(p.get("themes") or [])],
        })
        for r in rows:
            left.pop(r["code"])
    groups.sort(key=lambda g: (not g["stronger"], -len(g["rows"]), -g["before"]))
    return {"groups": groups, "loose": loose, "scanned": len(board), "total": len(scan["codes"])}


def register_text(gap: float | None, price: float | None, prev_close: float | None, limit: float) -> str:
    """今天会不会登记上，与复盘结算同一套规则。"""
    if gap is None or price is None or not prev_close:
        return "行情没取到"
    if at_limit(price, prev_close, limit):
        return "买不到（开盘涨停）"
    if price / prev_close >= 1 + CHASE / 100:
        return "不追（高开 6% 以上）"
    return f"会登记，开盘价 {price:.2f}"


def by_play(payload: dict, phase: str, rows: list[dict], quotes: dict, board: dict[str, dict], earlier: dict[str, dict], note: str = "") -> dict | None:
    """五种打法的票、板块信号、还拿着的票。旧交接包没有打法时返回 None。"""
    items = [p for p in payload["pool"] if p.get("plays")]
    if not items and not payload.get("scan"):
        return None
    index = {r["code"]: r for r in rows}
    tickets = []
    for p in items:
        r, q = index[p["code"]], quotes.get(p["code"]) or {}
        a = board.get((p.get("anchor") or {}).get("code", ""))
        t = {"code": p["code"], "name": p["name"], "plays": p["plays"], "themes": p.get("themes") or [], "news": p.get("news"), "gap": r["gap"], "grade": r["grade"],
             "register": register_text(r["gap"], q.get("gap_price"), q.get("prev_close"), p["limit"]), "diverge": bool(p.get("diverge")), "turn": r.get("turn")}
        if a:
            t["anchor"] = {"name": p["anchor"]["name"], "pct": round((a["price"] / a["prev_close"] - 1) * 100, 1)}
        if phase == "open10":
            t.update(early=r.get("early"), sealed=r.get("sealed"), volume=r.get("volume_hint"))
        elif phase != "auction":
            sealed = r.get("sealed")
            if phase == "close":  # 收盘看收盘价封没封住，不是 10:00 的
                sealed = at_limit(q.get("last_price"), q["prev_close"], p["limit"]) if q.get("prev_close") else None
            t.update(ten=r.get("ten"), sealed=sealed, ret=r.get("ret"), volume=r.get("volume_hint") if phase == "open30" else None)
        tickets.append(t)
    held = []
    for h in payload.get("holdings") or []:
        q = board.get(h["code"])
        held.append({**h, "pct": round((q["price"] / q["prev_close"] - 1) * 100, 1) if q else None})
    out = {"tickets": tickets, "holdings": held, "note": note}
    if phase == "auction":
        out["signals"] = new_seals(payload, board) if payload.get("scan") and not note else None
    else:
        before = ((earlier.get("auction") or {}).get("plays") or {}).get("signals")
        if before and not note:
            out["signals"] = {"groups": [{**g, "still": sum(sealed_now(board.get(r["code"])) for r in g["rows"])} for g in before["groups"]]}
    return out


def analyze(payload: dict, phase: str, quotes: dict[str, dict], earlier: dict[str, dict], facts: dict | None = None) -> dict:
    """按阶段产出逐票结论与主线、对手盘概况。earlier 为此前阶段的结果。"""
    cap = payload["state"]["cap"]
    rows = []
    for item in payload["pool"]:
        q = quotes.get(item["code"]) or {}
        gap = q.get("gap")
        g = grade(gap, item.get("band"), item["limit"])
        prev_amount = item.get("prev_amount")
        ratio = lambda amount: round(amount / prev_amount * 100, 1) if amount and prev_amount else None
        row = {
            "code": item["code"], "name": item["name"], "board": item.get("board"), "role": item.get("role"), "identity": item["identity"],
            "gap": gap, "gap_price": q.get("gap_price"), "gap_amount": q.get("gap_amount"), "grade": g, "volume_ratio": ratio(q.get("gap_amount")),
            "volume_note": "昨日封死、成交很少，比值天然偏高" if is_thin(item) else None,
            "rate": _rate(payload, item, g), "diverge": bool(item.get("diverge")),
        }
        if phase != "auction":
            ten = q.get("ten")
            row.update(ten=ten, ten_ratio=ratio(q.get("ten_amount")), result=None)
            if ten is not None and gap is not None:
                sealed = at_limit(q.get("ten_price"), q["prev_close"], item["limit"])
                row["volume_hint"] = volume_hint("open30", row["ten_ratio"], ten > gap, sealed, is_thin(item), bool(item.get("board")))
                row["turn"] = turned(item, ten, gap, sealed)
                row.update(sealed=sealed, result=judge_ten(g, gap, ten, sealed), rate=_rate(payload, item, g, "ten_up" if ten >= gap else "ten_down"))
        if phase == "close":
            last = q.get("last")
            row.update(
                ret=last,
                promoted=at_limit(q.get("last_price"), q["prev_close"], item["limit"]) if last is not None and item.get("board") else None,
                after_ten=round(((1 + last / 100) / (1 + row["ten"] / 100) - 1) * 100, 2) if last is not None and row.get("ten") is not None else None,
            )
        elif gap is None or (phase == "open30" and row["result"] is None):
            row["advice"] = "行情没取到，这只不判断"
        else:
            row["advice"] = advice(item, phase, g, row.get("result"), cap)
        rows.append(row)
    levels = volume_levels(rows)
    for row in rows:
        row["volume_level"] = levels.get(row["code"])
        row["read"] = read_auction(row)
    front = [r for r in rows if r["code"] in set(payload["main"]["front"]) and (r["grade"] if phase == "auction" else r.get("result"))]
    if phase == "auction":
        strong = [r for r in front if r["grade"] in STRONG_GRADES]
    else:
        strong = [r for r in front if r["result"] in STRONG_RESULTS]
    out: dict[str, Any] = {
        "phase": phase,
        "rows": rows,
        "missing": [r["name"] for r in rows if r["gap"] is None],
        "main": {
            "name": payload["main"].get("name"), "strong": len(strong), "total": len(front),
            # 只报几只强，不推断延续或退潮：2026-12-23 按比例推断两次都错
            "view": f"昨晚预期{payload['main']['expect']}" if payload["main"].get("expect") else "",
        },
        "rival": _spread(payload, quotes, {"auction": "gap", "open30": "ten", "close": "last"}[phase]),
    }
    before = (earlier.get("auction") or {}).get("main") or {}
    if phase == "open30" and before.get("total"):
        out["main"]["before"] = before["strong"]
    if out["rival"]:
        out["rival"]["pattern"] = _pattern(out["rival"])
        prior = _spread(payload, quotes, "gap")
        if phase == "open30" and prior:
            out["rival"].update(before=prior["spread"], change=_spread_change(prior["spread"], out["rival"]["spread"]))
    if phase == "open30":
        out["market"] = facts
        out["scenario"] = match_scenarios(payload["scenarios"], facts)
    return out


def signed(value: float | None) -> str:
    return "--" if value is None else f"{value:+.1f}%"


def money(value: float | None) -> str:
    if value is None:
        return "--"
    return f"{value / 1e8:.2f} 亿" if value >= 1e7 else f"{value / 1e4:.0f} 万"


def times(ratio: float | None) -> str:
    """占昨日全天成交额的比例；超过一倍时说倍数。"""
    if ratio is None:
        return ""
    return f"昨日全天的 {ratio / 100:.1f} 倍" if ratio >= 100 else f"昨日全天的 {ratio:.1f}%"


def ticket_text(r: dict, phase: str) -> list[str]:
    """一只票两行：先数字，再解读和历史参考。"""
    if phase == "close":
        return [f"- {r['name']} 竞价{r['grade'] or '无分档'} → 收盘 {signed(r['ret'])}{'，晋级' if r['promoted'] else ''}"]
    if r["gap"] is None:
        return [f"- {r['name']}：行情没取到"]
    rate = f"同类晋级 {r['rate']['promote']:.0%}（{r['rate']['n']} 只）" if r.get("rate") else ""
    if phase == "auction":
        head = f"- {r['name']} {signed(r['gap'])}，{r['grade'] or '无分档'}；竞价成交 {money(r.get('gap_amount'))}"
        if r["volume_ratio"] is not None:
            head += f"，{times(r['volume_ratio'])}{'，' + r['volume_level'] if r.get('volume_level') else ''}"
        line = f"竞价价 {r['gap_price']:.2f} 元" if r.get("gap_price") and r["grade"] in ("强于预期", "偏强", "偏弱") else ""
        return [head, "  " + "；".join(x for x in (r.get("read"), rate, line) if x)]
    head = f"- {r['name']} {signed(r['gap'])} → {signed(r.get('ten'))}，{r.get('result') or '未判断'}"
    note = "仍封住" if r.get("sealed") else "" if r.get("ten") is None else "高于竞价价" if r["ten"] >= r["gap"] else "跌破竞价价"
    return [head, "  " + "；".join(x for x in (note, r.get("volume_hint"), rate) if x)]


def compose_message(payload: dict, result: dict) -> tuple[str, str]:
    """推送文案：先主线，再对手盘，再按应对分组逐票分析。"""
    phase, state, main, rival = result["phase"], payload["state"], result["main"], result["rival"]
    title = f"{PHASES[phase]}｜{payload['target_date'][5:]}"
    lines = [f"{state['label']}，仓位 {state['cap']}，可试错 {state.get('tradable', 0)} 只"]
    if main["name"] and main["total"]:
        word = "偏强以上" if phase == "auction" else "强势延续"
        text = f"主线{main['name']}：前排 {main['total']} 只里 {main['strong']} 只{word}"
        if main.get("before") is not None:
            text += f"（竞价时 {main['before']} 只）"
        lines.append(text + (f"，{main['view']}" if main.get("view") and phase != "close" else ""))
    if rival:
        text = f"对手盘：{rival['main_name']} {rival['main']:+.2f}%，{rival['rival_name']} {rival['rival']:+.2f}%，{rival['pattern']}"
        if rival.get("change"):
            text += f"，差距{rival['change']}（{rival['before']:+.2f} → {rival['spread']:+.2f} 个百分点）"
        lines.append(text + "（仅供参考，不影响个股结论）")
    if result.get("scenario"):
        s = result["scenario"]
        lines.append(f"大盘剧本：{'暂落在「' + s['landed'] + '」，' if s['landed'] else ''}{s['note']}")
    groups: dict[str, list[dict]] = {}
    for r in result["rows"]:
        if r.get("diverge"):
            continue  # 分歧票单列在后面
        groups.setdefault("逐票结果" if phase == "close" else r["advice"], []).append(r)
    for head, rows in groups.items():
        lines += ["", f"{head}："]
        for r in rows:
            lines += ticket_text(r, phase)
    if phase != "close":
        lines += ["", "结论只看涨幅分档；量的大小是和今天票池里其他票比，解读为经验说法，未校准。仅为条件式提示，不构成买卖建议。"]
    return title, "\n".join(lines)


def volume_hint(phase: str, ratio: float | None, above: bool, sealed: bool, thin: bool, limit_up: bool = True) -> str:
    """量的提示，只说抽样里看得出差别的（只验过昨天涨停的票，limit_up=False 的只写百分比）：9:40 看封板机会；10:00 站在开盘价上时看守不守得住。不改结论。"""
    if ratio is None:
        return ""
    text = f"成交已到昨天的 {ratio:.0f}%"
    if thin:
        return text + "（昨天成交很少，不比大小）"
    small, big = VOLUME_EDGES[phase]
    if sealed or not limit_up or small <= ratio <= big:
        return text
    if phase == "open10":
        return text + ("，量大，封板机会较高，也容易回落" if ratio > big else "，量小，很难封住")
    if above:
        return text + ("，量大，多数能守住" if ratio > big else "，量小，封板机会小，守住的也少一些")
    return text


def turned(item: dict, value: float | None, gap: float | None, sealed: bool) -> str | None:
    """昨天分歧的做新票今天转没转强；其他票不判。"""
    if not item.get("diverge") or value is None or gap is None:
        return None
    return "已转强" if sealed or (value >= TURN_PCT and value > gap) else "还没转强"


def is_thin(item: dict) -> bool:
    """昨天零开板又没怎么成交：占比天然偏高，没有可比性。"""
    return item.get("opens") == 0 and (item.get("prev_amount") or 0) < THIN_AMOUNT


def analyze_early(payload: dict, quotes: dict[str, dict]) -> dict:
    """9:40：只看比开盘价高还是低、封没封住，不下结论（2026 年抽样：和收盘方向一致 75%，10:00 为 79%）。"""
    rows = []
    for item in payload["pool"]:
        q = quotes.get(item["code"]) or {}
        gap, early = q.get("gap"), q.get("early")
        sealed = at_limit(q.get("early_price"), q["prev_close"], item["limit"]) if early is not None else None
        amount, prev = q.get("early_amount"), item.get("prev_amount")
        ratio = round(amount / prev * 100, 1) if amount and prev else None
        rows.append({
            "code": item["code"], "name": item["name"], "gap": gap, "grade": grade(gap, item.get("band"), item["limit"]), "early": early,
            "sealed": sealed, "early_ratio": ratio, "turn": turned(item, early, gap, bool(sealed)),
            "volume_hint": volume_hint("open10", ratio, early is not None and gap is not None and early > gap, bool(sealed), is_thin(item), bool(item.get("board"))),
        })
    return {"phase": "open10", "rows": rows, "missing": [r["name"] for r in rows if r["early"] is None]}


DIVERGE_HEAD = "做新的分歧（登记过的首板，昨天没封住）："


def play_line(t: dict, phase: str) -> str:
    """按打法的一只票一行。"""
    now_ = t["gap"] if phase == "auction" else t.get({"open10": "early", "open30": "ten", "close": "ret"}[phase])
    since = None if now_ is None or t["gap"] is None else round(((1 + now_ / 100) / (1 + t["gap"] / 100) - 1) * 100, 1)
    move = "" if since is None else "封住" if t.get("sealed") else f"比开盘价 {since:+.1f}%"
    if phase == "close" and since is not None:
        move = t["register"].replace("会登记", "已登记") + (f"，{move}" if t["register"].startswith("会登记") else "")
    tail = [t.get("turn"), t["register"] if phase == "auction" else move]
    if t.get("volume"):
        tail.append(t["volume"])
    if phase == "auction" and t["grade"]:
        tail.append(f"竞价{t['grade']}")
    if t.get("anchor"):
        tail.append(f"老龙头{t['anchor']['name']} {signed(t['anchor']['pct'])}")
    if t.get("news") and phase == "auction":
        tail.append(f"新说法核实：{t['news']}")
    text = "；".join(x for x in tail if x)
    return f"- {'、'.join(t['plays'])}｜{t['name']} {signed(now_)}" + (f"：{text}" if text else "")


def compose_play_message(payload: dict, result: dict) -> tuple[str, str]:
    """按打法的推送：先板块，再登记的票，再还拿着的，其余收成一行。"""
    phase, state, plays = result["phase"], payload["state"], result["plays"]
    title = f"{PHASES[phase]}｜{payload['target_date'][5:]}"
    lines = [f"{state['label']}｜系统仓位 {state['cap']}"]
    signals = plays.get("signals")
    if phase == "auction" or signals:
        lines += ["", "板块（新票竞价封死）："]
    if signals is None and phase == "auction":
        lines.append(f"- {plays.get('note') or '没有取到全市场报价，不判断'}")
    elif signals and not signals["groups"]:
        lines.append("- 今天没有新票竞价封死" if phase == "auction" else "- 竞价时没有新票封死")
    for g in (signals or {}).get("groups", [])[:4]:
        if phase == "auction":
            head = "可能加强" if g["stronger"] else f"有 {len(g['rows'])} 只新票封死"
            names = "、".join(
                f"{r['name']}{'（约属）' if r['about'] else ''} 封单 {money(r['seal'])}" + (f"，占昨日成交 {r['ratio']}%" if r["ratio"] is not None else "") for r in g["rows"][:4]
            )
            also = "，也沾" + "、".join(f"{x['theme']}（昨天 {x['before']} 只）" for x in g["also"]) if g["also"] else ""
            lines.append(f"- {g['theme']}（昨天 {g['before']} 只涨停）{head}{also}：{names}" + (f"；登记的票：{'、'.join(g['mine'])}" if g["mine"] else ""))
        else:
            lines.append(f"- {g['theme']}：竞价封死 {len(g['rows'])} 只，{'收盘' if phase == 'close' else '现在'}还封着 {g['still']} 只")
    fresh, split = [t for t in plays["tickets"] if not t.get("diverge")], [t for t in plays["tickets"] if t.get("diverge")]
    lines += ["", "今天登记的票："] + [play_line(t, phase) for t in fresh]
    if not fresh:
        lines.append("- 没有")
    if split:
        lines += ["", DIVERGE_HEAD] + [play_line(t, phase) for t in split]
    if plays["holdings"]:
        lines += ["", "还拿着的票："]
        lines += [f"- {h['play']}｜{h['name']} 买入价 {h['price']:.2f}，到昨天 {signed(h['gain'])}，今天 {signed(h['pct'])}：{h['rule']}" for h in plays["holdings"]]
    mine = {t["code"] for t in plays["tickets"]}
    rest = [r for r in result["rows"] if r["code"] not in mine]
    up = lambda r, key: r.get(key) is not None and r["gap"] is not None and (r.get("sealed") or r[key] > r["gap"])
    word, good = {
        "auction": ("竞价偏强", lambda r: r["grade"] in STRONG_GRADES), "open10": ("封住或高于开盘价", lambda r: up(r, "early")),
        "open30": ("偏强", lambda r: r.get("result") in STRONG_RESULTS), "close": ("收盘高于开盘价", lambda r: up({**r, "sealed": False}, "ret")),
    }[phase]
    strong = [r["name"] for r in rest if good(r)]
    if rest:
        lines += ["", f"其他盯着的 {len(rest)} 只：{word} {len(strong)} 只" + (f"（{'、'.join(strong)}）" if strong else "")]
    lines += ["", "板块提示只说明今天哪里可能强，不是买入理由；登记只是纸面记录，不构成买卖建议。"]
    return title, "\n".join(lines)


def public_payload(payload: dict) -> dict:
    """给页面用的票池：题材名单有几千只，页面用不上。"""
    return {k: v for k, v in payload.items() if k != "scan"}


# ---------- 存取与执行 ----------


def snapshots_of(db, plan_id: int) -> dict[str, AuctionSnapshot]:
    return {s.phase: s for s in db.query(AuctionSnapshot).filter(AuctionSnapshot.plan_id == plan_id).all()}


def save_plan(text: str, drop: list[str], *, current: datetime | None = None) -> dict:
    """保存即锁定。当天 9:25 之后才导入的标为补录，不计入统计；已开始分析的不能再改。"""
    payload = parse_handoff(text)
    if drop:
        payload = remove_codes(payload, drop)
    current = current or now()
    late = current >= datetime.fromisoformat(payload["target_date"] + "T09:25:00")
    db = SessionLocal()
    try:
        plan = db.query(AuctionPlan).filter(AuctionPlan.target_date == payload["target_date"]).first()
        if plan and snapshots_of(db, plan.id):
            raise ValueError(f"{payload['target_date']} 的票池已经开始分析，不能再改")
        if not plan:
            plan = AuctionPlan(target_date=payload["target_date"])
            db.add(plan)
        plan.source_date, plan.payload, plan.late, plan.locked_at = payload["source_date"], payload, late, current
        db.commit()
        return serialize_plan(plan, {})
    finally:
        db.close()


def serialize_plan(plan: AuctionPlan, snaps: dict[str, AuctionSnapshot]) -> dict:
    return {
        "id": plan.id, "target_date": plan.target_date, "source_date": plan.source_date, "late": bool(plan.late),
        "locked_at": plan.locked_at.isoformat(timespec="seconds") if plan.locked_at else None, "payload": public_payload(plan.payload),
        "snapshots": {
            k: {"taken_at": s.taken_at.isoformat(timespec="seconds"), "result": s.result, "message": s.message,
                "notified": bool(s.notified), "notify_error": s.notify_error or ""}
            for k, s in snaps.items()
        },
    }


async def push(title: str, content: str) -> tuple[bool, str]:
    db = SessionLocal()
    try:
        enabled = db.query(NotifyChannel).filter(NotifyChannel.enabled.is_(True)).all()
        channels = [c for c in enabled if c.is_default] or enabled  # 没设默认渠道时，用全部已启用的
        targets = [(c.type, c.config or {}) for c in channels]
    finally:
        db.close()
    if not targets:
        return False, "没有已启用的通知渠道"
    notifier = NotifierManager()
    for kind, config in targets:
        notifier.add_channel(kind, config)
    result = await notifier.notify_with_result(title, content)
    return bool(result.get("success")), str(result.get("error") or "")


def quote_codes(payload: dict) -> list[str]:
    etf = payload["main"].get("etf")
    return [p["code"] for p in payload["pool"]] + ([etf["code"]] if etf else []) + [r["code"] for r in payload["rivals"]]


def _complete(payload: dict, phase: str, quotes: dict) -> bool:
    key = {"auction": "gap", "open10": "early", "open30": "ten", "close": "last"}[phase]
    ready = [p for p in payload["pool"] if (quotes.get(p["code"]) or {}).get(key) is not None]
    if phase == "close":
        ready = [p for p in ready if (quotes[p["code"]]["clock"] or "") >= "1500"]
    return len(ready) == len(payload["pool"])


def _play_board(payload: dict, phase: str, earlier: dict, day: str, current: datetime) -> tuple[dict, str]:
    """按打法判断要的报价：老龙头、还拿着的票；竞价时加全市场名单，10:00 加竞价封死过的票。返回 (报价, 不能判断板块的原因)。"""
    codes = [p["anchor"]["code"] for p in payload["pool"] if p.get("anchor")] + [h["code"] for h in payload.get("holdings") or []]
    note, scan = "", list((payload.get("scan") or {}).get("codes") or {})
    start, end = BOARD_LIVE[phase]
    if not (day == current.date().isoformat() and start <= current.strftime("%H%M") < end):
        # 补做时的买一、现价都不是当时的，不能冒充
        return {}, "不在 9:25～9:30，拿不到竞价封单" if phase == "auction" else f"不是{PHASES[phase]}当时做的，没有当时的报价"
    if phase == "auction":
        codes += scan
    else:
        groups = (((earlier.get("auction") or {}).get("plays") or {}).get("signals") or {}).get("groups") or []
        codes += [r["code"] for g in groups for r in g["rows"]]
    if not codes:
        return {}, note
    board = fetch_board(codes, day)
    if phase == "auction" and scan and not note and sum(c in board for c in scan) < len(scan) * 0.8:
        note = f"全市场报价只取到 {sum(c in board for c in scan)}／{len(scan)} 只，不判断板块"
    return board, note


_LOCK = asyncio.Lock()


async def run_phase(phase: str, *, target_date: str | None = None, notify: bool = True, final: bool = True) -> dict:
    """执行一个阶段。同一阶段只存一次；final=False 时行情不齐就先不存，留给下一分钟重试。"""
    if phase not in PHASES:
        raise ValueError("阶段不对")
    current = now()
    day = target_date or current.date().isoformat()
    if day > current.date().isoformat() or (day == current.date().isoformat() and current.strftime("%H%M") < READY_AT[phase]):
        raise ValueError(f"还没到{PHASES[phase]}的时间")
    async with _LOCK:
        db = SessionLocal()
        try:
            plan = db.query(AuctionPlan).filter(AuctionPlan.target_date == day).first()
            if not plan:
                return {"status": "no_plan", "note": f"{day} 没有导入票池"}
            snaps = snapshots_of(db, plan.id)
            if phase in snaps:
                return {"status": "exists", "note": f"{PHASES[phase]}已经做过"}
            plan_id, payload = plan.id, plan.payload
            earlier = {k: s.result for k, s in snaps.items()}
        finally:
            db.close()
        quotes = await asyncio.to_thread(fetch_quotes, quote_codes(payload), day)
        quotes = await asyncio.to_thread(fill_quotes, quotes, quote_codes(payload), phase, day, current)
        if not _complete(payload, phase, quotes) and not final:
            return {"status": "waiting", "note": "行情还不齐，稍后重试"}
        if not any(quotes.get(p["code"]) for p in payload["pool"]):
            return {"status": "no_data", "note": f"没有取到 {day} 的行情，可能休市或接口不可用"}
        # 全市场家数是实时口径，只在 10:00 附近取，补跑时不拿晚些时候的数据冒充
        live = day == current.date().isoformat() and "1000" <= current.strftime("%H%M") <= "1010"
        facts = await asyncio.to_thread(fetch_breadth) if phase == "open30" and live else None
        if phase == "open10":
            result, title, message = analyze_early(payload, quotes), PHASES[phase], ""  # 旧交接包没有打法，9:40 就没有文案
        else:
            result = analyze(payload, phase, quotes, earlier, facts)
            title, message = compose_message(payload, result)
        board, note = await asyncio.to_thread(_play_board, payload, phase, earlier, day, current)
        plays = by_play(payload, phase, result["rows"], quotes, board, earlier, note)
        if plays:
            result["plays"] = plays
            play_title, plays["message"] = compose_play_message(payload, result)
            if PUSH_BY_PLAY or phase in PLAY_ONLY:
                title, message = play_title, plays["message"]
            elif any(t["diverge"] for t in plays["tickets"]):  # 旧文案里没有分歧票，接在后面
                message += "\n\n" + "\n".join([DIVERGE_HEAD] + [play_line(t, phase) for t in plays["tickets"] if t["diverge"]])
        db = SessionLocal()
        try:
            snap = AuctionSnapshot(plan_id=plan_id, phase=phase, taken_at=current, result=result, message=message)
            db.add(snap)
            db.commit()
            if notify and message:
                ok, error = await push(title, message)
                snap.notified, snap.notify_error = ok, error
                db.commit()
        finally:
            db.close()
    return {"status": "ok", "note": f"{PHASES[phase]}完成"}


def stats() -> dict:
    """前推累计：竞价分档、10:00 复核、对手盘。补录的票池不计。"""
    db = SessionLocal()
    try:
        plans = {p.id: p for p in db.query(AuctionPlan).filter(AuctionPlan.late.is_(False)).all()}
        closes = [s.result for s in db.query(AuctionSnapshot).filter(AuctionSnapshot.phase == "close").all() if s.plan_id in plans]
        others = {(s.plan_id, s.phase): s.result for s in db.query(AuctionSnapshot).all() if s.plan_id in plans}
    finally:
        db.close()
    rows = [r for c in closes for r in c["rows"] if r.get("ret") is not None]

    def table(key: str, order: tuple[str, ...]) -> list[dict]:
        out = []
        for name in order:
            group = [r for r in rows if r.get(key) == name]
            promoted = [r["promoted"] for r in group if r["promoted"] is not None]
            after = [r["after_ten"] for r in group if r.get("after_ten") is not None]
            if group:
                out.append({
                    "name": name, "n": len(group), "promoted": sum(promoted), "promote_n": len(promoted),
                    "mean": round(sum(r["ret"] for r in group) / len(group), 2),
                    "after_ten": round(sum(after) / len(after), 2) if after else None,
                })
        return out

    plays: dict[tuple[str, str], list[float]] = {}
    for c in closes:  # 只算会登记上的；从开盘价算起，和登记的买入价一致
        for t in (c.get("plays") or {}).get("tickets", []):
            if t["register"].startswith("会登记") and t.get("ret") is not None and t["gap"] is not None:
                value = ((1 + t["ret"] / 100) / (1 + t["gap"] / 100) - 1) * 100
                for play in t["plays"]:
                    plays.setdefault((play, t["grade"] or "无分档"), []).append(value)

    rival = {}
    for phase in ("auction", "open30"):
        hit = total = 0
        for plan_id in plans:
            before = (others.get((plan_id, phase)) or {}).get("rival")
            after = (others.get((plan_id, "close")) or {}).get("rival")
            if before and after and before["spread"] and after["spread"] != before["spread"]:
                total += 1
                hit += (before["spread"] > 0) == (after["spread"] - before["spread"] > 0)
        rival[phase] = {"hit": hit, "n": total}
    turn: dict[str, list[float]] = {}  # 分歧票 9:40 转没转强，从那时到收盘各涨多少
    for plan_id in plans:
        end = {r["code"]: r.get("ret") for r in (others.get((plan_id, "close")) or {}).get("rows", [])}
        for r in (others.get((plan_id, "open10")) or {}).get("rows", []):
            if r.get("turn") and end.get(r["code"]) is not None:
                turn.setdefault(r["turn"], []).append(((1 + end[r["code"]] / 100) / (1 + r["early"] / 100) - 1) * 100)
    early = {}
    for phase, key in (("open10", "early"), ("open30", "ten")):  # 当时比开盘价高还是低，和收盘一不一致
        hit = total = 0
        for plan_id in plans:
            end = {r["code"]: r for r in (others.get((plan_id, "close")) or {}).get("rows", [])}
            for r in (others.get((plan_id, phase)) or {}).get("rows", []):
                last = (end.get(r["code"]) or {}).get("ret")
                if r.get(key) is not None and r.get("gap") is not None and last is not None:
                    total += 1
                    hit += (r[key] > r["gap"]) == (last > r["gap"])
        early[phase] = {"hit": hit, "n": total}
    return {
        "early": early,
        "turn": [{"name": k, "n": len(v), "mean": round(sum(v) / len(v), 2)} for k, v in turn.items()],
        "days": len(closes),
        "grades": table("grade", ("一字", "强于预期", "偏强", "偏弱", "弱于预期")),
        "results": table("result", ("维持强", "转强", "下调", "放弃", "转弱")),
        "rival": rival,
        "plays": [{"play": p, "grade": g, "n": len(v), "mean": round(sum(v) / len(v), 2)} for (p, g), v in sorted(plays.items())],
    }
