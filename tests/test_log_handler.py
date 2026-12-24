"""数据库日志处理器。"""

import logging
import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.web import log_handler
from src.web.models import LogEntry


@pytest.fixture
def session(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/logs.db", connect_args={"check_same_thread": False})
    LogEntry.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(log_handler, "SessionLocal", factory)
    monkeypatch.setattr(log_handler, "_ACTIVE_HANDLER", None)
    return factory


@pytest.fixture
def handler(session):
    h = log_handler.DBLogHandler()
    yield h
    h.close()


def _emit(handler, name, level, message):
    handler.handle(logging.LogRecord(name, level, __file__, 1, message, None, None))


def _saved(session):
    with session() as db:
        return [(row.logger_name, row.message) for row in db.query(LogEntry).order_by(LogEntry.id)]


def test_network_details_are_not_saved(session, handler):
    """网络库的明细不入库，它们的告警和业务 DEBUG 照旧入库"""
    for name in ("httpx", "httpcore.http11", "urllib3.connectionpool", "uvicorn.access"):
        _emit(handler, name, logging.INFO, "明细")
    _emit(handler, "httpx", logging.WARNING, "网络告警")
    _emit(handler, "src.core.t_monitor_scheduler", logging.DEBUG, "业务调试")
    handler.flush()
    assert _saved(session) == [("httpx", "网络告警"), ("src.core.t_monitor_scheduler", "业务调试")]


def test_single_writer_thread_saves_in_background(session, handler):
    """只有一个常驻线程，出错日志会很快自动入库"""
    _emit(handler, "src.x", logging.ERROR, "出错了")
    deadline = time.monotonic() + 5
    while not _saved(session) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _saved(session) == [("src.x", "出错了")]
    assert handler._thread.is_alive()
    assert sum(t.name == "db-log-writer" for t in threading.enumerate()) == 1


def test_close_saves_remaining_and_stops_thread(session):
    """关闭时写完剩余日志并结束线程"""
    h = log_handler.DBLogHandler()
    _emit(h, "src.x", logging.INFO, "最后一条")
    h.close()
    assert _saved(session) == [("src.x", "最后一条")]
    assert not h._thread.is_alive()


def test_slow_database_does_not_block_logging(session, handler, monkeypatch):
    """数据库写得慢时，打日志的线程不用等"""
    release = threading.Event()

    def slow_session():
        release.wait(5)
        return session()

    monkeypatch.setattr(log_handler, "SessionLocal", slow_session)
    _emit(handler, "src.x", logging.ERROR, "第一条")
    time.sleep(0.05)
    started = time.monotonic()
    _emit(handler, "src.x", logging.ERROR, "第二条")
    elapsed = time.monotonic() - started
    release.set()
    handler.flush()
    assert elapsed < 0.5
    assert [m for _, m in _saved(session)] == ["第一条", "第二条"]


def test_cleanup_runs_by_interval(session, handler, monkeypatch):
    """清理按时间间隔执行，不再每十次写入就数一遍"""
    calls = []
    monkeypatch.setattr(handler, "_cleanup", lambda db: calls.append(1))
    for i in range(30):
        _emit(handler, "src.x", logging.INFO, str(i))
        handler.flush()
    assert calls == []
    handler._last_cleanup -= log_handler.CLEANUP_INTERVAL
    _emit(handler, "src.x", logging.INFO, "到点")
    handler.flush()
    assert calls == [1]


def test_setup_logging_silences_network_loggers(session, monkeypatch):
    """启动时在源头关掉网络库的明细"""
    import server

    root = logging.getLogger()
    before_handlers, before_level = list(root.handlers), root.level
    try:
        server.setup_logging()
        assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)
        assert not logging.getLogger("uvicorn.access").isEnabledFor(logging.INFO)
        assert logging.getLogger("src.core.x").isEnabledFor(logging.DEBUG)
    finally:
        for h in [h for h in root.handlers if h not in before_handlers]:
            root.removeHandler(h)
            h.close()
        root.setLevel(before_level)
