"""共鸣棱镜卡片渲染(白瓷美术馆 × 虹彩琉璃双栏策展版)。

与既有的「典藏名录(羊皮纸)」「横幅详情(深色壁纸)」「共鸣蓝图(CAD工程图)」完全独立:
- 浅色白瓷画廊基底 + 虹彩光谱棱镜细带 + 一行紧凑统计 + 四列紧凑标本卡(不分页, 全部套装一张图)
- 每套只留: 名称 / 抽数 / 件均 / 进化次数 / 部件圆形图标与抽数
- 部件图标为圆形容器, 图标下方显示该部件抽数(赠=赠送, ·=未抽到; 旧缓存无明细不伪造)
- 数据口径完全复用 render_wardrobe_card.build_wardrobe_context，仅做视图派生
- 兼容新版逐件 clothDetails 缓存与旧版仅套装汇总缓存(不伪造未记录的单件抽数)

pytakumi 约束: 只用 flexbox，不用 grid / float / table / 伪元素 / :first-child，
避免 ◐(U+25D0) 与 ✦(U+2726) 豆腐块字符，等宽数字使用已注册字体 "Mono"。
"""

from __future__ import annotations

import json
import hashlib
from typing import Any
from datetime import datetime

from gsuid_core.logger import logger

from .cache import TimedCache
from .models import PoolType, WardrobeFilterMode
from .render_wardrobe_card import (
    localize_images,
    _render_cache_key,
    build_wardrobe_context,
)
from .resource.RESOURCE_PATH import NIKI_TEMPLATES

PRISM_TEMPLATE = "wardrobe_prism.html"

# 不分页: 全部套装渲染进一张图(四列紧凑网格)，后续套装增多也能一次看全
PRISM_PAGE_SIZE = 10**9
# 网格列数
PRISM_COLUMNS = 4
PITY_LIMIT = 20

_PIECE_TIERS: tuple[tuple[str, str, str], ...] = (
    ("lucky", "1-7 极欧", "#059669"),
    ("mid", "8-14 稳健", "#0284c7"),
    ("high", "15-19 偏高", "#d97706"),
    ("pity", "20 保底", "#e11d48"),
    ("gift", "赠件", "#9333ea"),
)

_SUIT_AVG_TIERS_5: tuple[tuple[str, str, str, float], ...] = (
    ("lucky", "≤12 抽/件", "#059669", 12.0),
    ("mid", "12-15 抽/件", "#0284c7", 15.0),
    ("high", "15-17 抽/件", "#d97706", 17.0),
    ("pity", ">17 抽/件", "#e11d48", float("inf")),
)

_SUIT_AVG_TIERS_4: tuple[tuple[str, str, str, float], ...] = (
    ("lucky", "≤5 抽/件", "#059669", 5.0),
    ("mid", "5-7 抽/件", "#0284c7", 7.0),
    ("high", "7-9 抽/件", "#d97706", 9.0),
    ("pity", ">9 抽/件", "#e11d48", float("inf")),
)


def piece_tier(draw_num: int, gift: bool = False) -> str:
    """单件抽数 → 棱镜色阶档位。"""
    if gift:
        return "gift"
    if draw_num <= 0:
        return "none"
    if draw_num <= 7:
        return "lucky"
    if draw_num <= 14:
        return "mid"
    if draw_num < PITY_LIMIT:
        return "high"
    return "pity"


def _fmt_date(ts: Any) -> str:
    """时间戳或时间字符串 → YYYY-MM-DD。"""
    if isinstance(ts, str):
        text = ts.strip()
        if not text:
            return ""
        try:
            return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d")
        except ValueError:
            return text[:10] if len(text) >= 10 and text[4] == "-" else ""
    try:
        num = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    if num > 10**11:
        num //= 1000
    try:
        return datetime.fromtimestamp(num).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _level_badge(level: int) -> tuple[str, str, str]:
    """星级 → (文案, 样式类, 图标资产名)。图标取 templates/images/icon/{名}.webp。"""
    if level >= 8:
        return "星冕", "lv8", "星冕"
    if level >= 5:
        return "5★", "lv5", "五星"
    return "4★", "lv4", "四星"


def _luck_verdict(avg_draw: float, pool_type: str) -> str:
    if avg_draw <= 0:
        return "待共鸣"
    is_four = str(pool_type).endswith("_4")
    if is_four:
        if avg_draw <= 5.5:
            return "极欧时刻"
        if avg_draw <= 7.5:
            return "稳健出货"
        return "积微成著"
    if avg_draw <= 13.5:
        return "极欧时刻"
    if avg_draw <= 16.0:
        return "稳健出货"
    return "厚积薄发"


def _suit_prism_view(suit: dict[str, Any], index: int, has_global_details: bool) -> dict[str, Any]:
    """将单套数据转为棱镜标本卡视图。"""
    raw_cloths = suit.get("cloths", []) or []
    suit_has_details = any(
        int(c.get("drawNumFirst", 0) or 0) > 0 or bool(c.get("gift"))
        for c in raw_cloths
    )
    is_collected = bool(suit.get("isCollected"))
    draws = int(suit.get("totalDrawNum", 0) or 0)
    avg = float(suit.get("avgDrawNum", 0) or 0)
    cloth_total = len(raw_cloths)
    owned_cloth = int(suit.get("ownedClothCount", 0) or 0)
    collected_slots = int(suit.get("collectedCount", 0) or 0)

    parts: list[dict[str, Any]] = []
    for c in raw_cloths:
        first = int(c.get("drawNumFirst", 0) or 0)
        second = int(c.get("drawNumSecond", 0) or 0)
        gift = bool(c.get("gift", False))
        # num: 图标下方显示的抽数文本。有逐件明细才给真实数字；旧缓存齐套不伪造；未抽到用 · 占位
        if suit_has_details:
            tier = piece_tier(first, gift)
            num = "赠" if gift else (str(first) if first > 0 else "·")
            lit = first > 0 or gift
        elif is_collected:
            tier = "owned"
            num = ""
            lit = True
        else:
            tier = "legacy"
            num = "·"
            lit = False
        parts.append(
            {
                "image": c.get("image", "") or "",
                "type": c.get("displayType", "") or "",
                "first": first,
                "second": second,
                "gift": gift,
                "lit": lit,
                "tier": tier,
                "num": num,
            }
        )

    if suit_has_details:
        progress_num = owned_cloth
    elif is_collected:
        progress_num = cloth_total
    elif cloth_total > 0 and draws > 0:
        progress_num = min(collected_slots, cloth_total)
    else:
        progress_num = 0

    progress_pct = round(progress_num / cloth_total * 100, 1) if cloth_total > 0 else (100.0 if is_collected else 0.0)
    if is_collected or (cloth_total > 0 and suit_has_details and owned_cloth >= cloth_total):
        status_cls, status_text = "ok", "已齐套 ✓"
    elif draws > 0 or progress_num > 0:
        status_cls = "part"
        status_text = f"收集中 {progress_num}/{cloth_total}" if cloth_total > 0 else "收集中"
    else:
        status_cls, status_text = "none", "未抽取"

    evo_count = int(suit.get("evolutionCount", 0) or 0)
    evo_total = int(suit.get("evolutionTotal", 0) or 0)
    level = int(suit.get("level", 5) or 5)
    lv_text, lv_cls, lv_icon = _level_badge(level)

    return {
        "index": index,
        "index_str": f"{index:02d}",
        "name": suit.get("subSuit", "") or "未知套装",
        "pool": suit.get("bigSuit", "") or "共鸣衣橱",
        "date": _fmt_date(suit.get("timestamp")),
        "level": level,
        "lv_text": lv_text,
        "lv_cls": lv_cls,
        "lv_icon": lv_icon,
        "img": suit.get("imgUrl", "") or "",
        "draws": draws,
        "avg": avg,
        "is_collected": is_collected,
        "touched": is_collected or draws > 0,
        "cloth_total": cloth_total,
        "progress_num": progress_num,
        "progress_pct": progress_pct,
        "collected_slots": collected_slots,
        "status_cls": status_cls,
        "status_text": status_text,
        "evo_count": evo_count,
        "evo_total": evo_total,
        "evo_pips": [i < evo_count for i in range(evo_total)],
        "suit_has_details": suit_has_details or (not has_global_details and is_collected),
        "parts": parts,
    }


def _build_distribution(
    all_suits: list[dict[str, Any]],
    has_piece_details: bool,
    pool_type: str = "limited_5",
) -> tuple[str, list[dict[str, Any]]]:
    """构建分布统计条(有逐件明细时统计单件抽数分布，旧缓存按星级阈值统计套装均耗分布)。"""
    if has_piece_details:
        counts = {k: 0 for k, _, _ in _PIECE_TIERS}
        for suit in all_suits:
            for c in suit.get("cloths", []) or []:
                t = piece_tier(int(c.get("drawNumFirst", 0) or 0), bool(c.get("gift", False)))
                if t in counts:
                    counts[t] += 1
        total = sum(counts.values()) or 1
        bars = [
            {
                "key": key,
                "label": label,
                "color": color,
                "count": counts[key],
                "pct": round(counts[key] / total * 100, 1) if sum(counts.values()) > 0 else 0,
            }
            for key, label, color in _PIECE_TIERS
        ]
        return "单件出货抽数分布", bars

    tiers = _SUIT_AVG_TIERS_4 if str(pool_type).endswith("_4") else _SUIT_AVG_TIERS_5
    counts = {k: 0 for k, _, _, _ in tiers}
    for suit in all_suits:
        draws = int(suit.get("totalDrawNum", 0) or 0)
        avg = float(suit.get("avgDrawNum", 0) or 0)
        if draws <= 0 or avg <= 0:
            continue
        for key, _, _, ceiling in tiers:
            if avg <= ceiling:
                counts[key] += 1
                break
    total = sum(counts.values()) or 1
    bars = [
        {
            "key": key,
            "label": label,
            "color": color,
            "count": counts[key],
            "pct": round(counts[key] / total * 100, 1) if sum(counts.values()) > 0 else 0,
        }
        for key, label, color, _ in tiers
    ]
    return "套装均耗分布(套数)", bars


def build_prism_context(
    data: dict,
    pool_type: PoolType | str = "limited_5",
    login_info: dict | None = None,
    get_user_dir_fn: Any = None,
    filter_mode: WardrobeFilterMode = "drawn",
    page: int = 1,
    page_size: int = PRISM_PAGE_SIZE,
) -> dict[str, Any] | None:
    """构建共鸣棱镜卡片上下文；无匹配套装时返回 None。"""
    full = build_wardrobe_context(
        data,
        pool_type,
        login_info,
        get_user_dir_fn,
        filter_mode,
        page=1,
        page_size=10**9,
    )
    if full is None:
        return None

    all_suits = full.get("clothes", []) or []
    effective_size = page_size if page_size and page_size > 0 else PRISM_PAGE_SIZE
    total_pages = max(1, (len(all_suits) + effective_size - 1) // effective_size)
    page = max(1, min(int(page or 1), total_pages))
    page_suits = all_suits[(page - 1) * effective_size : page * effective_size]

    has_piece_details = any(
        int(c.get("drawNumFirst", 0) or 0) > 0 or bool(c.get("gift"))
        for s in all_suits
        for c in (s.get("cloths") or [])
    )

    cards = [
        _suit_prism_view(suit, (page - 1) * effective_size + i + 1, has_piece_details)
        for i, suit in enumerate(page_suits)
    ]
    rows = [cards[i : i + PRISM_COLUMNS] for i in range(0, len(cards), PRISM_COLUMNS)]

    # 焦点展示：优先当前页第一套已抽过的套装，否则取全筛选第一套
    hero_source = next((s for s in page_suits if s.get("isCollected") or int(s.get("totalDrawNum", 0) or 0) > 0), page_suits[0])
    hero = _suit_prism_view(hero_source, (page - 1) * effective_size + 1, has_piece_details)

    drawn_suits = [s for s in all_suits if int(s.get("totalDrawNum", 0) or 0) > 0]
    top_suit = max(drawn_suits, key=lambda s: int(s.get("totalDrawNum", 0) or 0), default=None)
    luck_candidates = [s for s in drawn_suits if float(s.get("avgDrawNum", 0) or 0) > 0 and bool(s.get("isCollected"))]
    if not luck_candidates:
        luck_candidates = [s for s in drawn_suits if float(s.get("avgDrawNum", 0) or 0) > 0]
    luck_suit = min(luck_candidates, key=lambda s: float(s.get("avgDrawNum", 0) or 0), default=None)

    dist_title, dist_bars = _build_distribution(all_suits, has_piece_details, str(pool_type))

    owned_count = int(full.get("owned_count", 0) or 0)
    suit_count = int(full.get("suit_count", 0) or 0)
    completion_pct = round(owned_count / suit_count * 100, 1) if suit_count > 0 else 0.0
    avg_draw = float(full.get("avg_draw", 0) or 0)

    return {
        "nickname": full.get("nickname", "未知"),
        "role_id": full.get("role_id", ""),
        "level": full.get("level", 0),
        "avatar_path": full.get("avatar_path", ""),
        "pool_type": str(pool_type),
        "pool_label": full.get("pool_label", ""),
        "pool_subtitle": full.get("pool_subtitle", ""),
        "filter_mode": filter_mode,
        "filter_label": {
            "drawn": "抽到过的套装",
            "owned": "已共鸣套装",
            "all": "全部套装",
        }.get(filter_mode, "抽到过的套装"),
        "suit_count": suit_count,
        "owned_count": owned_count,
        "completion_pct": completion_pct,
        "total_draws": int(full.get("total_draws", 0) or 0),
        "avg_draw": avg_draw,
        "luck_verdict": _luck_verdict(avg_draw, str(pool_type)),
        "total_collected": int(full.get("total_collected", 0) or 0),
        "total_evolutions": int(full.get("total_evolutions", 0) or 0),
        "max_evolutions": int(full.get("max_evolutions", 0) or 0),
        "top_suit_name": (top_suit or {}).get("subSuit", "—"),
        "top_suit_draws": int((top_suit or {}).get("totalDrawNum", 0) or 0),
        "luck_suit_name": (luck_suit or {}).get("subSuit", "—"),
        "luck_suit_avg": float((luck_suit or {}).get("avgDrawNum", 0) or 0),
        "has_piece_details": has_piece_details,
        "dist_title": dist_title,
        "dist_bars": dist_bars,
        "hero": hero,
        "cards": cards,
        "rows": rows,
        "columns": PRISM_COLUMNS,
        "page": page,
        "total_pages": total_pages,
        "page_size": effective_size,
        "clothes": page_suits,
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "archive_code": "PRISM-" + datetime.now().strftime("%y%m%d") + "-" + str(pool_type).upper().replace("_", ""),
    }


_RENDER_CACHE = TimedCache(timeout=300, maxsize=16)


def _cache_key(
    context: dict[str, Any],
    pool_type: PoolType | str,
    filter_mode: WardrobeFilterMode,
    page: int,
    page_size: int,
    cache_tag: str,
) -> str:
    extra = json.dumps(
        {
            "tag": cache_tag,
            "cards": context.get("cards"),
            "dist_bars": context.get("dist_bars"),
            "hero": context.get("hero"),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return _render_cache_key(
        context,
        PRISM_TEMPLATE,
        pool_type,
        filter_mode,
        page,
        page_size,
        extra=hashlib.md5(extra.encode("utf-8")).hexdigest(),
    )


async def render_prism_card(
    data: dict,
    pool_type: PoolType | str = "limited_5",
    login_info: dict | None = None,
    get_user_dir_fn: Any = None,
    render_fn: Any = None,
    filter_mode: WardrobeFilterMode = "drawn",
    page: int = 1,
    page_size: int = PRISM_PAGE_SIZE,
    cache_tag: str = "",
) -> bytes | None:
    """渲染共鸣棱镜卡片(PNG bytes)；无数据或渲染失败返回 None。"""
    try:
        context = build_prism_context(
            data,
            pool_type,
            login_info,
            get_user_dir_fn,
            filter_mode,
            page=page,
            page_size=page_size,
        )
        if context is None:
            return None

        cache_key = _cache_key(context, pool_type, filter_mode, context["page"], page_size, cache_tag)
        cached = _RENDER_CACHE.get(cache_key)
        if cached is not None:
            logger.info("[niki棱镜] 渲染缓存命中, 直接复用上次图片")
            return cached

        # 本地化本页封面与单件缩略图，并同步回 hero 与 specimen cards
        suits_to_localize = list(context["clothes"])
        hero_raw = next((s for s in suits_to_localize if s.get("subSuit") == context["hero"]["name"]), None)
        await localize_images(suits_to_localize)

        for card, suit in zip(context["cards"], suits_to_localize):
            card["img"] = suit.get("imgUrl", "") or ""
            for part, cloth in zip(card["parts"], suit.get("cloths", []) or []):
                part["image"] = cloth.get("image", "") or ""
        if hero_raw is not None:
            context["hero"]["img"] = hero_raw.get("imgUrl", "") or ""

        html = NIKI_TEMPLATES.get_template(PRISM_TEMPLATE).render(**context)
        if not render_fn:
            logger.warning("[niki棱镜] render_fn 未提供")
            return None

        image = await render_fn(html, pool_type, context.get("suit_count", 0))
        if image:
            _RENDER_CACHE.set(cache_key, image)
        return image
    except Exception as e:
        logger.exception(f"[niki棱镜] 渲染失败: {e}")
        return None
