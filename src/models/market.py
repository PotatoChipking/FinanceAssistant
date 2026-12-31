from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import Enum
from zoneinfo import ZoneInfo


class MarketCode(str, Enum):
    CN = "CN"  # A股
    HK = "HK"  # 港股
    US = "US"  # 美股


def _closed_days(*ranges: tuple[str, str]) -> frozenset[date]:
    days = set()
    for first, last in ranges:
        day, end = date.fromisoformat(first), date.fromisoformat(last)
        while day <= end:
            days.add(day)
            day += timedelta(days=1)
    return frozenset(days)


# A 股休市日取自上交所公告（2026：c_20251222_10802507，2027：c_20261223_10841920），每年底补下一年。
# 港股、美股只登记了 2027 年元旦，其余节假日仍按周一至周五判断。
CLOSED_DAYS: dict[str, frozenset[date]] = {
    "CN": _closed_days(
        ("2026-01-01", "2026-01-03"), ("2026-02-15", "2026-02-23"), ("2026-04-04", "2026-04-06"),
        ("2026-05-01", "2026-05-05"), ("2026-06-19", "2026-06-21"), ("2026-09-25", "2026-09-27"), ("2026-10-01", "2026-10-07"),
        ("2027-01-01", "2027-01-03"), ("2027-02-05", "2027-02-13"), ("2027-04-03", "2027-04-05"),
        ("2027-05-01", "2027-05-05"), ("2027-06-09", "2027-06-09"), ("2027-09-15", "2027-09-15"), ("2027-10-01", "2027-10-07"),
    ),
    "HK": _closed_days(("2027-01-01", "2027-01-01")),
    "US": _closed_days(("2027-01-01", "2027-01-01")),
}


@dataclass
class TradingSession:
    """一个交易时段"""
    start: time
    end: time


@dataclass
class MarketDef:
    """市场定义"""
    code: MarketCode
    name: str
    timezone: str
    sessions: list[TradingSession]
    symbol_pattern: str  # 正则，用于校验股票代码格式

    def get_tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def is_trading_day(self, day: date | None = None) -> bool:
        """周一至周五且不在休市表里；休市表没覆盖的年份只按周几判断"""
        day = day or datetime.now(self.get_tz()).date()
        return day.weekday() < 5 and day not in CLOSED_DAYS.get(self.code.value, frozenset())

    def is_trading_time(self, dt: datetime | None = None) -> bool:
        """判断给定时间是否在交易时段内"""
        if dt is None:
            dt = datetime.now(self.get_tz())
        else:
            dt = dt.astimezone(self.get_tz())

        # 周末和节假日不交易
        if not self.is_trading_day(dt.date()):
            return False

        current_time = dt.time()
        return any(
            session.start <= current_time <= session.end
            for session in self.sessions
        )


# 预定义市场
MARKETS: dict[MarketCode, MarketDef] = {
    MarketCode.CN: MarketDef(
        code=MarketCode.CN,
        name="A股",
        timezone="Asia/Shanghai",
        sessions=[
            TradingSession(time(9, 30), time(11, 30)),
            TradingSession(time(13, 0), time(15, 0)),
        ],
        symbol_pattern=r"^[036]\d{5}$",
    ),
    MarketCode.HK: MarketDef(
        code=MarketCode.HK,
        name="港股",
        timezone="Asia/Hong_Kong",
        sessions=[
            TradingSession(time(9, 30), time(12, 0)),
            TradingSession(time(13, 0), time(16, 0)),
        ],
        symbol_pattern=r"^\d{5}$",
    ),
    MarketCode.US: MarketDef(
        code=MarketCode.US,
        name="美股",
        timezone="America/New_York",
        sessions=[
            TradingSession(time(9, 30), time(16, 0)),
        ],
        symbol_pattern=r"^[A-Z]{1,5}$",
    ),
}


@dataclass
class StockData:
    """标准化行情数据"""
    symbol: str
    name: str
    market: MarketCode
    current_price: float
    change_pct: float       # 涨跌幅 %
    change_amount: float    # 涨跌额
    volume: float           # 成交量（手）
    turnover: float         # 成交额（元）
    open_price: float
    high_price: float
    low_price: float
    prev_close: float
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class IndexData:
    """大盘指数数据"""
    symbol: str
    name: str
    market: MarketCode
    current_price: float
    change_pct: float
    change_amount: float
    volume: float
    turnover: float
    timestamp: datetime = field(default_factory=datetime.now)
