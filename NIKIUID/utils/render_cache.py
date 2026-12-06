"""渲染结果内容寻址缓存(手账/祝福/探索等卡片用)。

与 render_wardrobe_card._render_cache_key 同一思路: 同数据同参数直接复用
上次的 PNG(渲染是整套流程里最贵的一步)。键按整个模板上下文摘要计算,
数据变了自然换键; update_time 是渲染时刻标签(分钟粒度), 不进键 ——
缓存命中的图显示首次渲染的时间, 与衣柜/标本卡的既有口径一致。
"""

from __future__ import annotations

import json
import hashlib
from typing import Any

from .cache import TimedCache


def make_render_cache(timeout: float = 300.0, maxsize: int = 16) -> TimedCache:
    """每张卡一个缓存实例(与衣柜/标本卡口径一致: 300s + 16 条)。"""
    return TimedCache(timeout=timeout, maxsize=maxsize)


def context_cache_key(context: dict, template_name: str, extra: Any = None) -> str:
    """模板上下文 → 缓存键。update_time(渲染时刻)不参与。"""
    payload = {k: v for k, v in context.items() if k != "update_time"}
    if extra is not None:
        payload["__extra"] = extra
    raw = json.dumps(
        {"tpl": template_name, "ctx": payload},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def render_with_cache(
    cache: TimedCache,
    cache_key: str,
    template: Any,
    context: dict,
    render_fn: Any,
    log: Any,
    tag: str,
) -> Any | None:
    """查缓存 → 模板渲染 → 调 render_fn → 结果回存。渲染失败不污染缓存。"""
    cached = cache.get(cache_key)
    if cached is not None:
        log.info(f"[{tag}] 渲染缓存命中, 直接复用上次图片")
        return cached
    html = template.render(**context)
    if not render_fn:
        log.warning("render_fn not provided, returning None")
        return None
    image = await render_fn(html)
    if image:
        cache.set(cache_key, image)
    return image
