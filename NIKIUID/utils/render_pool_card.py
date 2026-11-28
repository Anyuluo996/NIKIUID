"""共鸣卡池日程卡片渲染。

进行中的卡池带套装预览图(与共鸣衣橱共用 suits/ 缓存和 320px 渲染缩略图),
常驻 / 往期只出文字 —— 那些是背景信息, 不值得为它们多下几十张原图。
"""

import time
from typing import Any
from datetime import datetime

from gsuid_core.logger import logger
from gsuid_core.ai_core.trigger_bridge import ai_return

from ..niki_config.prefix import niki_prefix
from .render_wardrobe_card import SUITS_DIR
from .services.pool_service import format_date, format_time, format_countdown, format_schedule_text
from .resource.RESOURCE_PATH import NIKI_TEMPLATES
from .services.image_service import (
    THUMB_QUALITY,
    THUMB_MAX_SIDE,
    THUMB_SUITS_DIR,
    thumb_name,
    png_name_of_url,
    bulk_convert_webp,
)
from .services.blessing_service import bulk_download_icons  # 通用下载器

# 距结束不足这么多秒, 倒计时标红
URGENT_SECONDS = 24 * 3600

# 「最近结束」区块显示几期
RECENT_COUNT = 3


def _to_file_url(path) -> str:
    return f"file:///{str(path.resolve()).replace(chr(92), '/')}"


async def localize_suit_previews(urls: list[str]) -> dict[str, str]:
    """套装预览图 URL → 本地文件 URL(缩略图优先, 其次原图, 都没有保留远程 URL)。"""
    unique = [u for u in dict.fromkeys(urls) if u]
    if not unique:
        return {}
    await bulk_download_icons(unique, SUITS_DIR)
    await bulk_convert_webp(
        [png_name_of_url(u) for u in unique],
        SUITS_DIR,
        THUMB_SUITS_DIR,
        max_side=THUMB_MAX_SIDE,
        quality=THUMB_QUALITY,
        name_fn=lambda name: thumb_name(name, THUMB_MAX_SIDE),
    )
    mapping: dict[str, str] = {}
    for url in unique:
        thumb = THUMB_SUITS_DIR / thumb_name(png_name_of_url(url), THUMB_MAX_SIDE)
        if thumb.is_file():
            mapping[url] = _to_file_url(thumb)
            continue
        original = SUITS_DIR / png_name_of_url(url)
        mapping[url] = _to_file_url(original) if original.exists() else url
    return mapping


def _suits_text(pool: dict[str, Any]) -> str:
    return " · ".join(f"{s['level_label']} {s['name']}" for s in pool["suits"] if s["name"])


def build_pool_context(schedule: dict[str, Any], now: int) -> dict[str, Any]:
    """日程 → 模板上下文(纯函数; preview 字段由渲染前再填)。"""
    open_pools = []
    for pool in schedule.get("open") or []:
        remaining = pool["end_ts"] - now
        open_pools.append(
            {
                "name": pool["name"],
                "time_range": f"{format_time(pool['start_ts'])} ~ {format_time(pool['end_ts'])}",
                "countdown": format_countdown(pool["end_ts"], now) or "即将结束",
                "urgent": 0 <= remaining < URGENT_SECONDS,
                "suits": [
                    {
                        "name": suit["name"],
                        "level": suit["level"],
                        "level_label": suit["level_label"],
                        "preview_image": suit.get("preview_image", ""),
                        "preview": "",
                    }
                    for suit in pool["suits"]
                ],
            }
        )

    upcoming = [
        {
            "name": pool["name"],
            "countdown": format_countdown(pool["start_ts"], now),
            "suits_text": _suits_text(pool),
        }
        for pool in schedule.get("upcoming") or []
    ]
    permanent = [
        {
            "name": pool["name"],
            "suit_count": len(pool["suits"]),
            "suits_text": _suits_text(pool),
        }
        for pool in schedule.get("permanent") or []
    ]
    ended = schedule.get("ended") or []
    recent = [
        {
            "name": pool["name"],
            "date_range": f"{format_date(pool['start_ts'])} ~ {format_date(pool['end_ts'])}",
            "suits_text": _suits_text(pool),
        }
        for pool in ended[:RECENT_COUNT]
    ]
    fetched_at = schedule.get("fetched_at") or 0

    return {
        "open": open_pools,
        "upcoming": upcoming,
        "permanent": permanent,
        "recent": recent,
        "ended_total": len(ended),
        "stale": bool(schedule.get("stale")),
        "fetched_time": format_time(fetched_at) if fetched_at else "-",
        "prefix": niki_prefix(),
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def _ai_return_pool(schedule: dict[str, Any], now: int) -> None:
    """把日程文字摘要通过 ai_return 交给 AI(普通触发时静默)。"""
    try:
        ai_return(format_schedule_text(schedule, now))
    except Exception as e:
        logger.warning(f"[NIKIUID] ai_return 卡池日程提取失败: {e}")


async def render_pool_card(
    schedule: dict[str, Any],
    render_fn: Any = None,
    now: int | None = None,
) -> bytes | None:
    """渲染卡池日程卡片。

    Args:
        schedule: pool_service.get_pool_schedule() 的返回
        render_fn: HTML → 图片 bytes 的渲染函数
        now: 当前秒级时间戳(默认取当前时间)

    Returns:
        PNG 图片字节, 失败返回 None
    """
    try:
        now = int(time.time()) if now is None else int(now)
        context = build_pool_context(schedule, now)

        # 只给「进行中」的套装下预览图
        preview_urls = [suit["preview_image"] for pool in context["open"] for suit in pool["suits"]]
        icon_map = await localize_suit_previews(preview_urls)
        for pool in context["open"]:
            for suit in pool["suits"]:
                suit["preview"] = icon_map.get(suit["preview_image"], "")

        template = NIKI_TEMPLATES.get_template("pool_schedule.html")
        html_content = template.render(**context)
        if render_fn:
            return await render_fn(html_content)

        logger.warning("render_fn not provided, returning None")
        return None
    except Exception as e:
        logger.exception(f"渲染卡池日程卡片失败: {e}")
        return None
