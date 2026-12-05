"""外置抽卡页面推送。

transport=外置时,nk抽卡页面 把「payload + 资产清单 + 用户头像字节」一次推给
niki-login(HMAC 签名),链接统一为 {NikiLoginUrl}/niki/gacha/{token} ——
多 bot 共享同一服务,无实例前缀。

资产调度完全在服务端:清单(key → 官方 CDN 源 URL)随 push 带上,
缺失项由服务端后台自拉取并转 webp 落盘;bot 侧不下载/转换/上传任何资产文件。
"""

from __future__ import annotations

import time

import httpx

from ..niki_login.transport import TransportError, _sign, _normalize_base_url

PUSH_TIMEOUT_S = 15.0


async def push_page(
    base_url: str,
    token: str,
    payload: dict,
    *,
    sources: dict[str, str] | None = None,
    avatar_b64: str = "",
    details: dict[str, list] | None = None,
) -> int:
    """推 payload + 资产清单 + 头像 + 未抽取套明细,返回服务端排队自拉取的资产数;失败抛 TransportError。

    服务端对清单做同名去重(已有的直接用),缺失项后台拉取 —— 本函数不等下载,
    立即返回;页面可先看,图陆续浮现。
    """
    ts = int(time.time())
    body = {
        "token": token,
        "payload": payload,
        "assets": sources or {},
        "avatar_b64": avatar_b64,
        "details": details or {},
        "ts": ts,
        "sig": _sign(["gacha", token, str(ts)]),
    }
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
    return int(data.get("pull_queued") or 0)
