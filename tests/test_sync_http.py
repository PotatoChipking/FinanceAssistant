"""共享同步 HTTP 客户端。"""

import http.server
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.core import http as core_http


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict] = []

    def do_GET(self):  # noqa: N802
        type(self).seen.append({"path": self.path, "peer": self.client_address, **self.headers})
        if self.path.startswith("/jump"):
            self.send_response(302)
            self.send_header("Location", "/ok")
        else:
            self.send_response(200)
            self.send_header("Set-Cookie", "sid=1; Path=/")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


@pytest.fixture
def server(monkeypatch):
    for key in core_http._SYNC_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    core_http.close_sync_client()
    _Handler.seen = []
    srv = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    core_http.close_sync_client()
    srv.shutdown()
    srv.server_close()


def test_sync_get_reuses_connection_and_keeps_headers(server):
    """连续请求复用同一条连接，各自的请求头互不串，也不带上次的 cookie"""
    core_http.sync_get(f"{server}/a", headers={"Referer": "https://gu.qq.com/"})
    core_http.sync_get(f"{server}/b", params={"x": "1"})
    first, second = _Handler.seen
    assert first["peer"] == second["peer"]
    assert first["Referer"] == "https://gu.qq.com/"
    assert "Referer" not in second and "Cookie" not in second
    assert second["path"] == "/b?x=1"


def test_sync_get_follow_redirects_is_per_request(server):
    """是否跟随跳转由每次调用决定，默认不跟"""
    assert core_http.sync_get(f"{server}/jump").status_code == 302
    assert core_http.sync_get(f"{server}/jump", follow_redirects=True).status_code == 200


def test_sync_client_is_shared_across_threads(server):
    """多线程并发拿到同一个客户端且请求都成功"""
    with ThreadPoolExecutor(8) as pool:
        clients = set(pool.map(lambda _: id(core_http.get_sync_client()), range(40)))
        codes = list(pool.map(lambda i: core_http.sync_get(f"{server}/{i}").status_code, range(40)))
    assert len(clients) == 1
    assert codes == [200] * 40


def test_sync_client_rebuilt_when_proxy_changes(server, monkeypatch):
    """设置页改代理后换新客户端，旧客户端不强行关闭"""
    old = core_http.get_sync_client()
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    new = core_http.get_sync_client()
    assert new is not old and not old.is_closed
    assert core_http.get_sync_client() is new
    old.close()


def test_sync_client_recreated_after_close(server):
    """关闭后再请求会自动新建，不报客户端已关闭"""
    old = core_http.get_sync_client()
    core_http.close_sync_client()
    assert old.is_closed
    assert core_http.sync_get(f"{server}/a").status_code == 200
