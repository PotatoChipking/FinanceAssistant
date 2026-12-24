"""Shared HTTP/runtime helpers for async data providers."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Coroutine
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from weakref import WeakKeyDictionary

import httpx

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_loop_lock = threading.Lock()
_clients: "WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = WeakKeyDictionary()


def resolve_http_proxy() -> str | None:
    """Resolve the user-configured proxy in the same order existing callers used."""

    try:
        from src.core.notifier import get_global_proxy

        proxy = (get_global_proxy() or "").strip()
        if proxy:
            return proxy
    except Exception:
        pass

    try:
        from src.config import Settings

        proxy = (Settings().http_proxy or "").strip()
        if proxy:
            return proxy
    except Exception:
        pass

    return None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _loop_lock:
        if _loop and _loop.is_running():
            return _loop

        loop = asyncio.new_event_loop()

        def _run() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        thread = threading.Thread(target=_run, name="finance-async-runtime", daemon=True)
        thread.start()
        _loop = loop
        _loop_thread = thread
        return loop


def run_sync(coro: Coroutine[Any, Any, Any]):
    """Run an async coroutine from sync code, including inside an existing event loop."""

    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()


async def get_async_client() -> httpx.AsyncClient:
    """Return a shared AsyncClient for the current event loop."""

    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client and not client.is_closed:
        return client

    proxy = resolve_http_proxy()
    kwargs: dict[str, Any] = {
        "headers": {"User-Agent": DEFAULT_USER_AGENT},
        "timeout": httpx.Timeout(10.0, connect=5.0),
        "follow_redirects": True,
    }
    if proxy:
        kwargs["proxy"] = proxy
    client = httpx.AsyncClient(**kwargs)
    _clients[loop] = client
    return client


async def aclose_clients() -> None:
    """Close all shared AsyncClient instances."""

    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        if not client.is_closed:
            await client.aclose()


# ---------- 同步共享客户端 ----------
#
# 每次 `with httpx.Client()` 都会重新加载一遍证书并建连接，高频采集时反复申请大块内存。
# httpx.Client 本身线程安全，全进程共用一个即可；headers / timeout / follow_redirects
# 由调用方逐次传入，默认值与 httpx 一致。

_SYNC_ENV_KEYS = tuple(
    name
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    for name in (key, key.lower())
) + ("SSL_CERT_FILE", "SSL_CERT_DIR")

_sync_client: tuple[tuple[str | None, ...], httpx.Client] | None = None
_sync_client_lock = threading.Lock()


def _sync_env_fingerprint() -> tuple[str | None, ...]:
    return tuple(os.environ.get(key) for key in _SYNC_ENV_KEYS)


def get_sync_client() -> httpx.Client:
    """返回全进程共享的同步客户端。

    httpx 只在创建时读取代理和证书环境变量，而代理可以在设置页随时改，
    所以环境变量变了就换新客户端；旧的不主动关闭，等用着它的请求结束后自然释放。
    """

    global _sync_client
    env = _sync_env_fingerprint()
    current = _sync_client
    if current and current[0] == env and not current[1].is_closed:
        return current[1]
    with _sync_client_lock:
        current = _sync_client
        if current and current[0] == env and not current[1].is_closed:
            return current[1]
        # 原来每次新建客户端，不会带上次的 cookie；共享后也不保存 cookie
        client = httpx.Client(cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])))
        _sync_client = (env, client)
        return client


def sync_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
    follow_redirects: bool = False,
) -> httpx.Response:
    """用共享客户端发 GET，可在任意线程调用。"""

    return get_sync_client().get(
        url,
        params=params,
        headers=headers,
        timeout=timeout,
        follow_redirects=follow_redirects,
    )


def close_sync_client() -> None:
    """应用退出时关闭共享客户端；之后再有请求会自动新建。"""

    global _sync_client
    with _sync_client_lock:
        current, _sync_client = _sync_client, None
    if current:
        current[1].close()
