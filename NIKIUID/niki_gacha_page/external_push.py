"""外置抽卡页面推送。

transport=外置时,nk抽卡页面 把 payload 推到 niki-login(HMAC 签名),
链接统一为 {NikiLoginUrl}/niki/gacha/{token} —— 多 bot 共享同一服务,无实例前缀。
资产按内容文件名跨 bot 去重:服务端返回缺失清单,插件只补传本地已有的文件。
"""

from __future__ import annotations

import time
import base64
import asyncio
from typing import Callable
from pathlib import Path

import httpx

from gsuid_core.logger import logger

from ..niki_login.transport import TransportError, _sign, _normalize_base_url

PUSH_TIMEOUT_S = 15.0
UPLOAD_TIMEOUT_S = 30.0  # 批量上传: 32 文件/批, 3 批并发(见 upload_assets)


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
    """补传缺失资产,返回成功数。resolve_file(key) 给出本地文件,给不出则跳过。

    走批量端点(32 文件/批, 3 批并发): 每文件一次 EdgeOne→openresty 往返 ~0.2s,
    冷启动引导数百文件时逐个上传要几十秒, 合批压到 1-2s。
    """
    base = _normalize_base_url(base_url)

    async def _read(key: str) -> tuple[str, str, bytes] | None:
        folder, _, fname = key.partition("/")
        if not folder or not fname:
            return None
        # 解析(可能含 webp 现场转换, CPU/IO 密集)丢线程池, 不卡事件循环
        path = await asyncio.to_thread(resolve_file, key)
        if path is None or not path.is_file():
            return None
        content = await asyncio.to_thread(path.read_bytes)
        return folder, fname, content

    prepared = [p for p in await asyncio.gather(*(_read(k) for k in missing)) if p]
    if not prepared:
        return 0

    # 32 文件/批;单批过大(EO/反代缓冲)反而慢, 批间并发 3
    batch_size = 32
    batches = [prepared[i : i + batch_size] for i in range(0, len(prepared), batch_size)]
    sem = asyncio.Semaphore(3)
    stored = 0

    async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_S, trust_env=False) as client:

        async def send(batch: list[tuple[str, str, bytes]]) -> int:
            ts = int(time.time())
            body = {
                "files": [
                    {"folder": folder, "fname": fname, "data_b64": base64.b64encode(content).decode()}
                    for folder, fname, content in batch
                ],
                "ts": ts,
                "sig": _sign(["gbatch", str(ts)]),
            }
            try:
                async with sem:
                    resp = await client.post(f"{base}/niki/gacha/assetBatch", json=body)
            except httpx.HTTPError as err:
                logger.debug(f"[niki抽卡页面] 资产批传失败({len(batch)} 文件): {err!r}")
                return 0
            if resp.status_code != 200:
                logger.debug(f"[niki抽卡页面] 资产批传被拒: HTTP {resp.status_code}")
                return 0
            try:
                data = resp.json()
                if not isinstance(data, dict) or not data.get("ok"):
                    raise ValueError("not ok")
            except ValueError:
                logger.debug("[niki抽卡页面] 资产批传返回非协议数据")
                return 0
            return int(data.get("stored") or 0)

        results = await asyncio.gather(*(send(b) for b in batches))
    stored = sum(results)
    if stored < len(prepared):
        logger.debug(f"[niki抽卡页面] 资产批传完成 {stored}/{len(prepared)}")
    return stored
