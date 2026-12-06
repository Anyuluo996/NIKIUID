"""抽卡页面 payload 构建: 衣橱上下文 → 全量抽取数据(五星+四星)。

三种工作模式: 本地预热(下载+转 WebP)、外置清单(collect_sources)、
惰性明细(collect_details, 未抽取套装不进 /data)。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable
from datetime import datetime
from urllib.parse import quote

from gsuid_core.logger import logger

from .state import GACHA_PAGE_TTL, PAGE_SUIT_MAX_SIDE, PAGE_CLOTH_MAX_SIDE
from ..utils.render_wardrobe_card import (
    SUITS_DIR,
    CLOTHS_DIR,
    build_wardrobe_context,
)
from ..utils.resource.RESOURCE_PATH import USER_DATA_PATH
from ..utils.services.image_service import (
    WEBP_SUITS_DIR,
    WEBP_CLOTHS_DIR,
    png_name_of_url,
    bulk_convert_webp,
)
from ..utils.services.blessing_service import bulk_download_icons

_POOL_GROUPS: dict[tuple[int, int], tuple[str, str, str]] = {
    (2, 5): ("limited_5", "五星限定", "五星限定典藏名录"),
    (2, 8): ("limited_8", "星冕限定", "星冕限定典藏名录"),
    (2, 4): ("limited_4", "四星限定", "四星限定典藏名录"),
    (1, 5): ("permanent_5", "常驻五星", "常驻五星典藏名录"),
    (1, 4): ("permanent_4", "常驻四星", "常驻四星典藏名录"),
}
_POOL_ORDER = ["limited_5", "limited_8", "limited_4", "permanent_5", "permanent_4"]
# 分组 key -> (标题, 副标题)
_POOL_META: dict[str, tuple[str, str]] = {key: (label, subtitle) for key, label, subtitle in _POOL_GROUPS.values()}


def _asset_fname(url: str, folder: str) -> str:
    """远程图标 URL → 页面资产文件名。

    尺寸段用 `_w数字`(stem 以 `_数字` 结尾的官方名很常见, 裸数字段会撞):换缩档不撞旧缓存。
    """
    side = PAGE_CLOTH_MAX_SIDE if folder == "cloth" else PAGE_SUIT_MAX_SIDE
    stem = png_name_of_url(url)[:-4]
    return f"{stem}_w{side}.webp"


def _asset_url(url: str, base_url: str, folder: str) -> str:
    """把图标 URL 映射到固定资产路径(远程 URL 与 file:// 缓存 URL 均取尾文件名)。"""
    if not url:
        return ""
    return f"{base_url}/niki/gacha/asset/{folder}/{quote(_asset_fname(url, folder))}"


def _page_suit(suit: dict[str, Any], base_url: str, suit_id: int) -> dict[str, Any]:
    cloths = []
    for c in suit.get("cloths", []) or []:
        cloths.append(
            {
                "clothId": str(c.get("clothId", "") or ""),
                "name": str(c.get("name", "") or ""),
                "displayType": str(c.get("displayType", "") or ""),
                "image": _asset_url(str(c.get("image", "") or ""), base_url, "cloth"),
                "drawNumFirst": int(c.get("drawNumFirst", 0) or 0),
                "drawNumSecond": int(c.get("drawNumSecond", 0) or 0),
                "gift": bool(c.get("gift", False)),
                "owned": bool(c.get("owned")),
            }
        )
    return {
        "id": suit_id,
        "name": str(suit.get("subSuit", "") or ""),
        "pool": str(suit.get("bigSuit", "") or ""),
        "level": int(suit.get("level", 5) or 5),
        "preview": _asset_url(str(suit.get("imgUrl", "") or ""), base_url, "suit"),
        "totalDrawNum": int(suit.get("totalDrawNum", 0) or 0),
        "avgDrawNum": float(suit.get("avgDrawNum", 0) or 0),
        "collectedCount": int(suit.get("collectedCount", 0) or 0),
        "ownedClothCount": int(suit.get("ownedClothCount", 0) or 0),
        "clothTotal": len(cloths),
        "evolutionCount": int(suit.get("evolutionCount", 0) or 0),
        "evolutionTotal": int(suit.get("evolutionTotal", 0) or 0),
        "isCollected": bool(suit.get("isCollected")),
        # 抽到过(含未抽齐): 网页端只对从未抽到的套装置灰
        "touched": bool(suit.get("isCollected")) or int(suit.get("totalDrawNum", 0) or 0) > 0,
        "cloths": cloths,
    }


def _pool_stats(suits: list[dict[str, Any]]) -> dict[str, Any]:
    collected = sum(s["collectedCount"] for s in suits)
    total_draw = sum(s["totalDrawNum"] for s in suits)
    return {
        "total": len(suits),
        "owned": sum(1 for s in suits if s["isCollected"]),
        "totalDraws": total_draw,
        "avgDraws": round(total_draw / collected, 1) if collected else 0,
        "collected": collected,
        "evolutionCount": sum(s["evolutionCount"] for s in suits),
        "evolutionTotal": sum(s["evolutionTotal"] for s in suits),
    }


async def build_page_payload(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
    base_url: str,
    *,
    preheat: bool = True,
    collect_sources: dict[str, str] | None = None,
    collect_details: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """构建网页全量数据(五星+四星, 限定+常驻)。无套装数据返回 None。

    preheat=False(外置推送模式)跳过本地图标下载/转换 —— 资产由 niki-login
    按 collect_sources 清单自拉取, bot 侧完全不碰资产文件。
    未抽取套装(从无抽数且未齐套)的逐件明细不进 payload, 经 collect_details
    带给存储端(/suit/{id} 惰性下发), /data 体积砍半以上。
    """
    state = data.get("state", {})
    if not state.get("suitCardListData"):
        return None

    # 按星级取全量(filter_mode=all, 单页装下全部), 复用渲染管线的视图规范化
    level_ctxs = []
    for pool in ("limited_5", "limited_4"):
        ctx = build_wardrobe_context(
            data,
            pool,
            login_info,
            get_user_dir_fn,
            filter_mode="all",
            page=1,
            page_size=10**9,
        )
        if ctx:
            level_ctxs.append(ctx)
    if not level_ctxs:
        return None

    # 图标源 URL 清单(本地预热与外置清单共用);avatar 的源不在 payload 数据里, 由 push 直传字节
    cloth_urls: list[str] = []
    suit_urls: list[str] = []
    for ctx in level_ctxs:
        for suit in ctx["clothes"]:
            if suit.get("imgUrl"):
                suit_urls.append(suit["imgUrl"])
            for cloth in suit.get("cloths", []) or []:
                if cloth.get("image"):
                    cloth_urls.append(cloth["image"])
    if collect_sources is not None:
        for u in suit_urls:
            collect_sources[f"suit/{_asset_fname(u, 'suit')}"] = u
        for u in cloth_urls:
            collect_sources[f"cloth/{_asset_fname(u, 'cloth')}"] = u

    if preheat:
        # 预热图标本地缓存(与图片渲染共用目录); 失败不阻塞, 页面用占位图兜底
        try:
            if cloth_urls:
                # 冷缓存(新实例/新池子)要拉数百张, 提高并发(默认 8 块×8 串行太保守)
                await bulk_download_icons(cloth_urls, CLOTHS_DIR, chunk_size=16, concurrency=16)
            if suit_urls:
                await bulk_download_icons(suit_urls, SUITS_DIR, chunk_size=16, concurrency=16)
        except Exception as e:
            logger.warning(f"[niki抽卡页面] 图标下载失败(页面将显示占位图): {e}")

        # 预转换 WebP 压缩缓存(漏掉的由资产路由按需兜底); 失败不阻塞生成
        try:
            await asyncio.gather(
                bulk_convert_webp(
                    [png_name_of_url(u) for u in cloth_urls],
                    CLOTHS_DIR,
                    WEBP_CLOTHS_DIR,
                    max_side=PAGE_CLOTH_MAX_SIDE,
                    name_fn=lambda n: n[:-4] + f"_w{PAGE_CLOTH_MAX_SIDE}.webp",
                ),
                bulk_convert_webp(
                    [png_name_of_url(u) for u in suit_urls],
                    SUITS_DIR,
                    WEBP_SUITS_DIR,
                    max_side=PAGE_SUIT_MAX_SIDE,
                    name_fn=lambda n: n[:-4] + f"_w{PAGE_SUIT_MAX_SIDE}.webp",
                ),
            )
        except Exception as e:
            logger.warning(f"[niki抽卡页面] WebP 压缩失败(路由将按需转换): {e}")

    # 跨星级行聚合后再按固定池序输出(限定五星→星冕→限定四星→常驻五星→常驻四星)
    groups: dict[str, list[dict[str, Any]]] = {}
    suit_seq = 0
    for ctx in level_ctxs:
        for suit in ctx["clothes"]:
            kind = "permanent" if suit.get("cardType") == 1 else "limited"
            level = int(suit.get("level", 5) or 5)
            # 星冕池按限定处理: level 8 恒进 limited_8, 避免 permanent_8 不在池序里被静默丢弃
            key = "limited_8" if level == 8 else f"{kind}_{level}"
            touched = bool(suit.get("isCollected")) or int(suit.get("totalDrawNum", 0) or 0) > 0
            suit_seq += 1
            page_suit = _page_suit(suit, base_url, suit_seq)
            if not touched:
                if collect_details is not None:
                    collect_details[str(suit_seq)] = page_suit["cloths"]
                page_suit["cloths"] = []
            groups.setdefault(key, []).append(page_suit)

    # 限定五星并入星冕池: 星冕套装(最新)排在最前, 统计与展示都包含
    crown = groups.get("limited_8") or []
    if crown:
        groups["limited_5"] = crown + (groups.get("limited_5") or [])

    pools: list[dict[str, Any]] = []
    for key in _POOL_ORDER:
        suits = groups.get(key)
        if not suits:
            continue
        label, subtitle = _POOL_META.get(key, ("", ""))
        pools.append(
            {
                "key": key,
                "label": label,
                "subtitle": subtitle,
                "stats": _pool_stats(suits),
                "suits": suits,
            }
        )

    first = level_ctxs[0]
    role_id = str(first.get("role_id", "") or "")
    avatar_asset = ""
    if role_id:
        avatar_file = USER_DATA_PATH / role_id / "avatar.png"
        if avatar_file.exists():
            avatar_asset = f"{base_url}/niki/gacha/asset/avatar/{quote(role_id)}.png"

    return {
        "version": 1,
        "ttlMinutes": GACHA_PAGE_TTL // 60,
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "base": {
            "nickname": str(first.get("nickname", "未知") or "未知"),
            "uid": role_id,
            "level": int(first.get("level", 0) or 0),
            "avatar": avatar_asset,
        },
        "pools": pools,
    }
