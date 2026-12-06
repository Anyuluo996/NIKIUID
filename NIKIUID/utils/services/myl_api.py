"""MYL API POST 统一通道: 签名 → 请求 → 解码 → code 校验。

全插件 16 处 `myl_sign_params + session.post + status 判断 + json/snappy 解码`
样板的公共实现。约定:

- session 由调用方传入(`get_api_session()` 在调用方模块内解析, 测试按模块
  属性打补丁的契约不被破坏);
- decode 非空时走自定义解码(通常是 snappy: `lambda raw: json.loads(
  decompress_snappy_payload(raw).decode("utf-8"))`, lambda 在调用方模块求值,
  decompress 的补丁点同样保留);
- 失败一律返回 None(HTTP 非 200 / 网络异常 / 解码失败 / code 不在白名单),
  具体失败形态不外泄 —— 需要区分失败原因的场景(如 resonance 的用户可见
  fail_reason、start_sync 的严格 code==0)不适用本通道, 保持原样。
"""

from __future__ import annotations

import json
from typing import Any, Callable

import aiohttp

from gsuid_core.logger import logger

from ..auth.passport import myl_sign_params

DecodeFn = Callable[[bytes], dict]


async def post_myl_api(
    session: aiohttp.ClientSession,
    url: str,
    params: dict[str, Any],
    *,
    tag: str,
    timeout: float = 30.0,
    decode: DecodeFn | None = None,
    ok_codes: tuple[int | None, ...] | None = (0, None),
    headers: dict[str, str] | None = None,
) -> dict | None:
    """签名 POST 一次 MYL 接口, 返回完整响应信封; 失败返回 None。

    ok_codes=None 跳过 code 校验(裸数据端点, 如 map 系列直接返回 {"stages": ...})。
    headers 仅个别历史带 Referer 的端点需要(suit/list、note/book/info), 默认不带。
    """
    try:
        async with session.post(
            url,
            json=myl_sign_params(params.copy()),
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status != 200:
                logger.warning(f"[{tag}] HTTP {resp.status}")
                return None
            # 统一读 raw: JSON 端点本地解码, snappy 端点交调用方 decode
            raw = await resp.read()
            data = decode(raw) if decode else json.loads(raw.decode("utf-8"))
    except Exception as e:
        logger.warning(f"[{tag}] 请求失败: {e}")
        return None
    if ok_codes is not None:
        code = data.get("code")
        if code not in ok_codes:
            logger.warning(f"[{tag}] code={code} info={data.get('info', '')}")
            return None
    return data
