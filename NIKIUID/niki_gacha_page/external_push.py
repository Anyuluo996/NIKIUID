"""外置抽卡页面推送。

transport=外置时,nk抽卡页面 把 payload 推到 niki-login(HMAC 签名),
链接统一为 {NikiLoginUrl}/niki/gacha/{token} —— 多 bot 共享同一服务,无实例前缀。
资产按内容文件名跨 bot 去重:服务端返回缺失清单,插件只补传本地已有的文件。
"""

from __future__ import annotations

import time
import asyncio
from typing import Callable
from pathlib import Path

import httpx

from gsuid_core.logger import logger

from ..niki_login.transport import TransportError, _sign, _normalize_base_url

PUSH_TIMEOUT_S = 15.0
UPLOAD_TIMEOUT_S = 30.0
UPLOAD_CONCURRENCY = 8


async def push_page(base_url: str, token: str, payload: dict) -> list[str] | None:
    """推 payload 到服务端,返回缺失资产 key 列表(folder/fname);失败抛 TransportError。"""
    ts = int(time.time())
    body = {"token": token, "payload": payload, "ts": ts, "sig": _sign(["gacha", token, str(ts)])}
    url = f"{_normalize_base_url(base_url)}/niki/gacha/push"
    try:
        async with httpx.AsyncClient(timeout=PUSH_TIMEOUT_S, trust_env=False) as client:
            resp = await client.post(url, json=body)
    except httpx.HTTPError as err:
        raise TransportError(f"外置抽卡页 push 网络错误: {err!r}") from err
    if resp.status_code != 200:
        raise TransportError(f"外置抽卡页 push 返回 HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("not a dict")
    except ValueError as err:
        # 反代截断/网关错误页等非协议响应, 与 poll 同款防护
        raise TransportError("外置抽卡页 push 返回非协议数据") from err
    if not data.get("ok"):
        raise TransportError(f"外置抽卡页 push 被拒绝: {data.get('msg', 'unknown')}")
    missing = data.get("missing")
    return [k for k in missing if isinstance(k, str)] if isinstance(missing, list) else []


async def upload_assets(
    base_url: str,
    missing: list[str],
    resolve_file: Callable[[str], Path | None],
) -> int:
    """并发补传缺失资产,返回成功数。resolve_file(key) 给出本地文件,给不出则跳过。"""
    base = _normalize_base_url(base_url)
    sem = asyncio.Semaphore(UPLOAD_CONCURRENCY)

    async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_S, trust_env=False) as client:

        async def one(key: str) -> bool:
            folder, _, fname = key.partition("/")
            if not folder or not fname:
                return False
            # 解析(可能含 webp 现场转换, CPU/IO 密集)丢线程池, 不卡事件循环
            path = await asyncio.to_thread(resolve_file, key)
            if path is None or not path.is_file():
                return False
            ts = int(time.time())
            sig = _sign(["gasset", key, str(ts)])
            try:
                async with sem:
                    resp = await client.post(
                        f"{base}/niki/gacha/asset",
                        params={"folder": folder, "fname": fname, "ts": ts, "sig": sig},
                        content=await asyncio.to_thread(path.read_bytes),
                    )
            except httpx.HTTPError as err:
                logger.debug(f"[niki抽卡页面] 资产上传失败 {key}: {err!r}")
                return False
            if resp.status_code != 200:
                logger.debug(f"[niki抽卡页面] 资产上传被拒 {key}: HTTP {resp.status_code}")
                return False
            return True

        results = await asyncio.gather(*(one(key) for key in missing))
    return sum(1 for ok in results if ok)
