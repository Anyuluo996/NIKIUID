"""探索统计卡片渲染。

官方手账风版式: 深绿横幅页首 + 奶油纸双列地区卡片 + 分段进度条
(参考官方奇想手账落地页视觉, 2026-11-29)。
"""

from typing import Any
from pathlib import Path
from datetime import datetime

from gsuid_core.logger import logger
from gsuid_core.ai_core.trigger_bridge import ai_return

from ..niki_config.prefix import niki_prefix
from .resource.RESOURCE_PATH import NIKI_TEMPLATES, USER_DATA_PATH
from .services.image_service import (
    THUMB_QUALITY,
    thumb_name,
    png_name_of_url,
    bulk_convert_webp,
)
from .services.blessing_service import bulk_download_icons
from .services.explore_stats_service import CATALOG_ICONS, format_explore_stats_text

# 道具图标缓存目录(官方 catalog 图标, 运行时下载) + 行内 64px 缩略图
EXPLORE_ICON_DIR = USER_DATA_PATH / "explore_icons"
EXPLORE_ICON_THUMB_DIR = USER_DATA_PATH / "explore_icons_thumb"
ICON_THUMB_MAX_SIDE = 64  # 圆片 30 CSS px @2x = 60px, 64px 留足余量

TEMPLATE_NAME = "explore_stats.html"


def _pct(collected: int, total: int) -> int:
    if total <= 0:
        return 0
    return round(collected / total * 100)


def _to_file_url(path: Path) -> str:
    return f"file:///{str(path.resolve()).replace(chr(92), '/')}"


def _item_view(item: dict) -> dict:
    catalog_id = item["catalog"]
    collected, total = item["collected"], item["total"]
    pct = _pct(collected, total)
    return {
        "catalog": catalog_id,
        "name": item["name"],
        "collected": collected,
        "total": total,
        "pct": pct,
        "full": collected >= total and total > 0,
        "icon_url": CATALOG_ICONS.get(catalog_id, ""),
        "icon": "",
        # 分段进度条(10 段)的填充数
        "segs": round(pct / 10),
        "counts": f"{collected}/{total}",
    }


# 分区主题色(分段进度条配色)
REGION_ACCENTS = {
    "心愿原野": "#e78ab0",
    "伊赞之土": "#e09a5f",
    "蜗牛城": "#8fb598",
    "万相境": "#9c8cf2",
    "花焰群岛": "#e2704e",
    "无忧岛": "#52b3a4",
    "丹青屿": "#64a8e0",
    "丹青之境": "#8d9dd6",
    "西西亚": "#e2b96a",
}


def _region_view(region: dict, index: int) -> dict:
    accent = REGION_ACCENTS.get(region["name"], "#9aa7b8")
    return {
        "name": region["name"],
        "collected": region["collected"],
        "total": region["total"],
        "pct": _pct(region["collected"], region["total"]),
        "full": region["collected"] >= region["total"] and region["total"] > 0,
        "accent": accent,
        "index": f"{index:02d}",
        "rows": [_item_view(i) for i in region["items"]],
    }


def _split_columns(entries: list[dict]) -> list[list[dict]]:
    """按道具数贪心分双列(高卡片均衡)。"""
    left: list[dict] = []
    right: list[dict] = []
    lc = rc = 0
    for entry in entries:
        n = len(entry["rows"])
        if lc <= rc:
            left.append(entry)
            lc += n
        else:
            right.append(entry)
            rc += n
    return [left, right]


def build_explore_context(stats: dict) -> dict:
    """stats → 模板上下文(按地图分组; 键名 rows 避开 Jinja 的 dict.items)。"""
    regions = []
    for i, region in enumerate(stats.get("regions") or []):
        regions.append(_region_view(region, i + 1))

    xx = stats.get("xixiya")
    xixiya = None
    if xx:
        xixiya = _region_view(xx, len(regions) + 1)

    overall = None
    if regions:
        collected = sum(r["collected"] for r in regions)
        total = sum(r["total"] for r in regions)
        overall = {
            "collected": collected,
            "total": total,
            "pct": _pct(collected, total),
            # 西西亚是官方分母口径, 不计进地图总进度
            "segs": round(_pct(collected, total) / 10),
        }

    return {
        "regions": regions,
        "xixiya": xixiya,
        "overall": overall,
        "columns": _split_columns(list(regions) + ([xixiya] if xixiya else [])),
        "prefix": niki_prefix(),
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


async def localize_explore_icons(urls: list[str]) -> dict[str, str]:
    """官方图标 URL → 本地 64px 缩略图 URL(原图缓存 + webp 转换都秒回, 缺失保留远程 URL)。"""
    unique = [u for u in dict.fromkeys(urls) if u]
    if not unique:
        return {}
    await bulk_download_icons(unique, EXPLORE_ICON_DIR)
    names = [png_name_of_url(u) for u in unique]
    await bulk_convert_webp(
        names,
        EXPLORE_ICON_DIR,
        EXPLORE_ICON_THUMB_DIR,
        max_side=ICON_THUMB_MAX_SIDE,
        quality=THUMB_QUALITY,
        name_fn=lambda name: thumb_name(name, ICON_THUMB_MAX_SIDE),
    )
    mapping: dict[str, str] = {}
    for url in unique:
        name = png_name_of_url(url)
        thumb = EXPLORE_ICON_THUMB_DIR / thumb_name(name, ICON_THUMB_MAX_SIDE)
        if thumb.is_file():
            mapping[url] = _to_file_url(thumb)
            continue
        original = EXPLORE_ICON_DIR / name
        mapping[url] = _to_file_url(original) if original.is_file() else url
    return mapping


def _ai_return_explore(stats: dict) -> None:
    """文字摘要交给 AI(普通触发时静默)。"""
    try:
        ai_return(format_explore_stats_text(stats))
    except Exception as e:
        logger.warning(f"[NIKIUID] ai_return 探索统计提取失败: {e}")


async def render_explore_card(
    stats: dict,
    render_fn: Any = None,
) -> bytes | None:
    """渲染探索统计卡片。

    Args:
        stats: explore_stats_service.get_explore_stats() 的返回
        render_fn: HTML → 图片 bytes 的渲染函数

    Returns:
        PNG 图片字节, 失败返回 None
    """
    try:
        context = build_explore_context(stats)

        icon_urls = [row["icon_url"] for region in context["regions"] for row in region["rows"]]
        if context["xixiya"]:
            icon_urls += [row["icon_url"] for row in context["xixiya"]["rows"]]
        icon_map = await localize_explore_icons(icon_urls)
        for region in context["regions"]:
            for row in region["rows"]:
                row["icon"] = icon_map.get(row["icon_url"], "")
        if context["xixiya"]:
            for row in context["xixiya"]["rows"]:
                row["icon"] = icon_map.get(row["icon_url"], "")

        html_content = NIKI_TEMPLATES.get_template(TEMPLATE_NAME).render(**context)
        if render_fn:
            return await render_fn(html_content)
        logger.warning("render_fn not provided, returning None")
        return None
    except Exception as e:
        logger.exception(f"渲染探索统计卡片失败: {e}")
        return None
