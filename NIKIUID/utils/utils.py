"""NIKIUID 通用工具函数。"""

from __future__ import annotations

import asyncio
from typing import TypeVar, Callable

import httpx
import aiohttp

# 共享 HTTP 会话, 按事件循环缓存: 生产进程只有一个事件循环 → 全程复用连接池;
# 测试里每个用例一个新 loop, 各自拿各自的会话, 旧会话不会被带到新 loop 上
_api_sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}
_download_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}

_T = TypeVar("_T")


def _loop_scoped(store: dict, factory: Callable[[], _T], is_closed: Callable[[_T], bool]) -> _T:
    loop = asyncio.get_running_loop()
    client = store.get(loop)
    if client is None or is_closed(client):
        for old_loop, old in list(store.items()):
            if is_closed(old) or old_loop.is_closed():
                store.pop(old_loop, None)
        client = factory()
        store[loop] = client
    return client


def _new_api_session() -> aiohttp.ClientSession:
    # 共享的只是连接池, 不是登录态: 各接口鉴权都在请求体(token/sign), cookie 一律不存,
    # 免得上一个用户的会话 cookie 被带给下一个用户。今天的实现每次新建会话、请求间
    # 本来就不共享 cookie, 所以去掉 cookie 不改变任何行为
    return aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())


def get_api_session() -> aiohttp.ClientSession:
    """MYL / KV 等数据请求共用的 aiohttp 会话。

    每次请求都新建 ClientSession 意味着每次都重新握手 TCP+TLS; 共享会话后同一轮刷新里
    的十几个请求复用连接。超时仍由各调用点的 ClientTimeout(total=...) 单独控制。
    (Passport 登录接口不走这里, 保持每次独立会话 —— 登录不频繁, 且不冒任何串会话的风险)
    """
    return _loop_scoped(_api_sessions, _new_api_session, lambda s: s.closed)


def get_download_client() -> httpx.AsyncClient:
    """批量下载共用的 httpx 客户端, 传给 core 的 download(sess=...)。

    download() 不传 sess 时每次新建 httpx.AsyncClient 且从不关闭(连接泄漏);
    上千张图共用一个客户端还能复用 keep-alive 连接。
    """
    return _loop_scoped(_download_clients, httpx.AsyncClient, lambda c: c.is_closed)


async def close_shared_clients() -> None:
    """停机/重载时关闭共享会话: 不关会留一串 Unclosed 警告, 重载时旧模块的连接也没人回收。

    关掉的实例仍留在表里也没关系, 下次 get_* 发现已关闭会重新建。
    """
    for session in list(_api_sessions.values()):
        if not session.closed:
            await session.close()
    for client in list(_download_clients.values()):
        if not client.is_closed:
            await client.aclose()
    _api_sessions.clear()
    _download_clients.clear()
