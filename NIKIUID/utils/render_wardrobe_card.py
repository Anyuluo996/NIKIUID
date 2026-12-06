"""共鸣衣橱卡片渲染(单件明细 + 进化次数版)

上下文在前端复刻算法(见 services/draw_num_service.py)产出的
clothDetails / evolutionCount 基础上构建, 模板层只管展示。
"""

import json
import hashlib
from typing import Any
from datetime import datetime

from gsuid_core.logger import logger
from gsuid_core.ai_core.trigger_bridge import ai_return

from .cache import TimedCache
from .models import PoolType, WardrobeFilterMode
from .encoding import fix_encoding
from .render_image import to_file_url
from .resource.RESOURCE_PATH import NIKI_TEMPLATES, USER_DATA_PATH
from .services.image_service import (
    THUMB_QUALITY,
    THUMB_MAX_SIDE,
    THUMB_SUITS_DIR,
    THUMB_CLOTHS_DIR,
    THUMB_MAX_SIDE_CLOTHS,
    thumb_name,
    png_name_of_url,
    bulk_convert_webp,
)
from .services.blessing_service import bulk_download_icons  # 通用下载器

# 单件图标与套装预览图缓存目录
SUITS_DIR = USER_DATA_PATH / "suits"
CLOTHS_DIR = USER_DATA_PATH / "cloths"

# 每页套装数(单件网格较占高度, 分页渲染)
PAGE_SIZE = 8


def _get_level(suit: dict[str, Any]) -> int:
    """从原始数据中获取星级"""
    return suit.get("level", 5)


def _get_name(suit: dict[str, Any]) -> str:
    """从原始数据中获取套装名"""
    name_list = suit.get("name", [])
    if name_list and isinstance(name_list[0], dict):
        return fix_encoding(name_list[0].get("text", ""))
    return ""


def _get_pool_name(suit: dict[str, Any]) -> str:
    """从原始数据中获取卡池名"""
    pool_list = suit.get("card_pool_name", [])
    if pool_list and isinstance(pool_list[0], dict):
        return fix_encoding(pool_list[0].get("text", ""))
    return ""


def _get_img_url(suit: dict[str, Any]) -> str:
    """从原始数据中获取图片URL"""
    return suit.get("preview_image", "") or suit.get("image", "")


def _get_timestamp(suit: dict[str, Any]) -> int:
    """从原始数据中获取时间戳"""
    ts = suit.get("card_start_timestamp", 0)
    if ts:
        return ts
    time_str = suit.get("card_start_time", "")
    if time_str:
        try:
            dt = datetime.strptime(time_str, "%Y-%m-%d %H:%M:%S")
            return int(dt.timestamp())
        except Exception:
            pass
    return 0


def _matches_pool_type(suit: dict[str, Any], pool_type: PoolType | str) -> bool:
    """根据请求的卡池类型筛选套装

    限定五星(含星冕 level=8): 星冕池按限定口径统计与展示
    """
    level = _get_level(suit)
    pt = str(pool_type)
    if pt == "limited_8":
        return level == 8
    if pt == "limited_5":
        return level in (5, 8)
    expected_level = 5 if pt.endswith("_5") else 4
    return level == expected_level


def _safe_int(val: Any) -> int:
    """宽松转 int, 脏数据(非数值字符串/容器)回落 0。"""
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _resolve_evolution_counts(suit: dict[str, Any], owned_set: set[str]) -> tuple[int, int]:
    """解析套装的 (已进化次数, 可进化总数)。

    优先复用刷新阶段合并进 suit 的 evolutionCount / evolutionTotal;
    若旧缓存或未抽到的套装缺少该字段(evolutionTotal == 0), 直接从
    evolutions1/2/3 与 owned_set 现场兜底计算, 避免显示 0/0。
    计数恒被钳位到 [0, total], 脏缓存不会渲染出负数或越界星标。
    """
    evo_total = _safe_int(suit.get("evolutionTotal"))
    if evo_total > 0:
        evo_count = _safe_int(suit.get("evolutionCount"))
        return max(0, min(evo_count, evo_total)), evo_total

    evo_ids: list[str] = []
    for key in ("evolutions1", "evolutions2", "evolutions3"):
        raw = suit.get(key)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = None
        if isinstance(raw, dict) and raw.get("evolution_suit_id"):
            evo_ids.append(str(raw["evolution_suit_id"]))

    # 去重: 脏数据里同一进化 id 重复出现会把计数算超 total
    evo_ids = list(dict.fromkeys(evo_ids))
    if not evo_ids:
        return 0, 0
    return sum(1 for eid in evo_ids if eid in owned_set), len(evo_ids)


def _to_local_file_url(path: Any) -> str:
    try:
        return to_file_url(path)
    except Exception:
        return ""


def collect_render_resource_urls(state: dict) -> tuple[list[str], list[str]]:
    """从原始 suitCardListData 收集渲染资源 URL(去重保序)。

    返回 (套装预览图 URL 列表, 单件图标 URL 列表), 供「下载资源」
    命令批量预热本地缓存, 避免首次渲染时边渲染边下载数百张图。
    """
    suit_urls: list[str] = []
    cloth_urls: list[str] = []
    for suit in state.get("suitCardListData", []) or []:
        img = suit.get("preview_image") or suit.get("image") or ""
        if img:
            suit_urls.append(img)
        raw_cloths = suit.get("cloths", "[]")
        try:
            cloths = json.loads(raw_cloths) if isinstance(raw_cloths, str) else raw_cloths
        except Exception:
            cloths = []
        for cloth in cloths or []:
            url = cloth.get("image") or ""
            if url:
                cloth_urls.append(url)
    return list(dict.fromkeys(suit_urls)), list(dict.fromkeys(cloth_urls))


async def localize_images(clothes: list[dict]) -> None:
    """把套装预览图与单件图标替换为本地缩略图(下载原图 + 转 WebP 缩图)。

    渲染端用到: 套装预览最多 150 CSS px(杂志名录焦点图), 单件图标 44 CSS px,
    2x 超采样后分别需要 300px / 88px —— 统一转 320px(套装) / 160px(单件)
    的 WebP 缩略图即可。原图单张最大 7.9MB, 全页直接内联原图会让 HTML
    膨胀到 27MB, pytakumi 解码成为渲染第一瓶颈; 缩略图缺失时回退原图,
    再缺失才保留远程 URL。
    """
    # 未缓存的图标并发下载(串行的话首次渲染要一张等一张); 已存在的秒回
    cloth_urls: list[str] = []
    for suit in clothes:
        for cloth in suit.get("cloths", []) or []:
            url = cloth.get("image") or ""
            if url:
                cloth_urls.append(url)
    if cloth_urls:
        await bulk_download_icons(cloth_urls, CLOTHS_DIR)

    suit_urls = [s.get("imgUrl") for s in clothes if s.get("imgUrl")]
    if suit_urls:
        await bulk_download_icons(suit_urls, SUITS_DIR)

    # 生成渲染缩略图(并发转换; 已缓存且未过期则秒回)
    await bulk_convert_webp(
        [png_name_of_url(u) for u in cloth_urls],
        CLOTHS_DIR,
        THUMB_CLOTHS_DIR,
        max_side=THUMB_MAX_SIDE_CLOTHS,
        quality=THUMB_QUALITY,
        name_fn=lambda n: thumb_name(n, THUMB_MAX_SIDE_CLOTHS),
    )
    await bulk_convert_webp(
        [png_name_of_url(u) for u in suit_urls],
        SUITS_DIR,
        THUMB_SUITS_DIR,
        max_side=THUMB_MAX_SIDE,
        quality=THUMB_QUALITY,
        name_fn=lambda n: thumb_name(n, THUMB_MAX_SIDE),
    )

    # 同一次本地化里同一文件解析一次(同一图标跨套装重复出现时避免重复 stat/resolve)
    local_memo: dict[tuple[str, str, int], str] = {}

    def _local(url: str, folder: Any, thumb_folder: Any, max_side: int) -> str:
        if not url:
            return url
        filename = url.split("/")[-1]
        if not filename.endswith(".png"):
            filename += ".png"
        memo_key = (str(thumb_folder), filename, max_side)
        if memo_key in local_memo:
            return local_memo[memo_key]
        thumb_path = thumb_folder / thumb_name(filename, max_side)
        if thumb_path.is_file():
            result = _to_local_file_url(thumb_path)
        else:
            local_path = folder / filename
            result = _to_local_file_url(local_path) if local_path.exists() else url
        local_memo[memo_key] = result
        return result

    for suit in clothes:
        suit["imgUrl"] = _local(suit.get("imgUrl") or "", SUITS_DIR, THUMB_SUITS_DIR, THUMB_MAX_SIDE)
        for cloth in suit.get("cloths", []) or []:
            cloth["image"] = _local(cloth.get("image") or "", CLOTHS_DIR, THUMB_CLOTHS_DIR, THUMB_MAX_SIDE_CLOTHS)


def build_wardrobe_context(
    data: dict,
    pool_type: PoolType | str = "limited_5",
    login_info: dict | None = None,
    get_user_dir_fn: Any = None,
    filter_mode: WardrobeFilterMode = "owned",
    page: int = 1,
    page_size: int | None = None,
) -> dict[str, Any] | None:
    """构建共鸣衣橱模板上下文

    Args:
        data: journal_data 字典
        pool_type: 卡池类型 ("limited_5" | "limited_4" | "permanent_5" | "permanent_4")
        login_info: 登录信息
        get_user_dir_fn: 获取用户目录的函数
        filter_mode: "owned" 只看已共鸣 / "all" 全部
        page: 页码(1 起, 每页 page_size 套, 默认 PAGE_SIZE)
        page_size: 每页套装数(杂志风紧凑模板用 16, 横幅详情模板用 8)

    Returns:
        模板上下文; 无匹配套装时返回 None
    """
    logger.debug(
        "build_wardrobe_context pool_type=%s filter_mode=%s page=%s",
        pool_type,
        filter_mode,
        page,
    )

    state = data.get("state", {})
    resonance_data = state.get("reasonaceCardData", {})

    raw_suits = state.get("suitCardListData", [])
    owned_suit_ids = resonance_data.get("ownedSuitIds", [])
    owned_set = {str(sid) for sid in owned_suit_ids}

    # 按星级筛选
    filtered_suits = [s for s in raw_suits if _matches_pool_type(s, pool_type)]

    # 按拥有状态筛选
    if filter_mode == "owned":
        filtered_suits = [s for s in filtered_suits if str(s.get("suit_id", "")) in owned_set]
    elif filter_mode == "drawn":
        # 抽到过的套装(含未抽齐): 有共鸣抽数 或 在已共鸣名单里。
        # ownedSuitIds 只含齐套套装, 抽了 5/10 件的套装不在其中, 不能只看名单
        filtered_suits = [
            s
            for s in filtered_suits
            if str(s.get("suit_id", "")) in owned_set or int(s.get("totalDrawNum", 0) or 0) > 0
        ]

    if not filtered_suits:
        return None

    # 转换数据格式(渲染时转换, 不保存转换后的数据)
    all_clothes = []
    for suit in filtered_suits:
        suit_id = str(suit.get("suit_id", ""))
        is_owned = suit_id in owned_set

        # 单件明细(共鸣抽数计算服务合并进来的 clothDetails)
        cloths_view = []
        for cloth in suit.get("clothDetails", []) or []:
            cloths_view.append(
                {
                    "clothId": str(cloth.get("clothId", "")),
                    "name": fix_encoding(str(cloth.get("name", "") or "")),
                    "displayType": str(cloth.get("displayType", "") or ""),
                    "image": str(cloth.get("image", "") or ""),
                    "drawNumFirst": int(cloth.get("drawNumFirst", 0) or 0),
                    "drawNumSecond": int(cloth.get("drawNumSecond", 0) or 0),
                    # 盲盒赠送件: 有所有权但抽数为 0
                    "gift": bool(cloth.get("gift", False)),
                    "owned": int(cloth.get("drawNumFirst", 0) or 0) > 0 or bool(cloth.get("gift", False)),
                }
            )

        # 旧缓存无 clothDetails 时, 从 cloths JSON 字符串补齐(抽数为 0)
        if not cloths_view:
            try:
                raw_cloths = suit.get("cloths", "[]")
                parsed = json.loads(raw_cloths) if isinstance(raw_cloths, str) else raw_cloths
                for cloth in parsed or []:
                    cloths_view.append(
                        {
                            "clothId": str(cloth.get("cloth_id", "")),
                            "name": fix_encoding(str(cloth.get("name", "") or "")),
                            "displayType": str(cloth.get("display_type", "") or ""),
                            "image": str(cloth.get("image", "") or ""),
                            "drawNumFirst": 0,
                            "drawNumSecond": 0,
                            "gift": False,
                            "owned": False,
                        }
                    )
            except Exception:
                pass

        evo_count, evo_total = _resolve_evolution_counts(suit, owned_set)

        all_clothes.append(
            {
                "subSuit": _get_name(suit),
                "bigSuit": _get_pool_name(suit),
                "level": _get_level(suit),
                "cardType": int(suit.get("card_type", 2) or 2),
                "poolType": "limited",
                # 共鸣抽数数据(前端复刻算法)
                "avgDrawNum": float(suit.get("averageDrawNum", 0) or 0),
                "totalDrawNum": int(suit.get("totalDrawNum", 0) or 0),
                "collectedCount": int(suit.get("collectedCount", 0) or 0),
                # 去重后的单件拥有数(collectedCount 是槽位数, 含重抽)
                "ownedClothCount": sum(1 for c in cloths_view if c["owned"]),
                # totalDrawNum 已是 Σ(times_from_last + 1) —— 每抽到的一件都计 1 抽, 与线上
                # 「总计共鸣次数」同口径(10529: 179)。初版算法的 totalDrawNum 是未 +1 的
                # Σtimes, 当时页头要靠 + collectedCount 才等于真实抽数; 11-01 数值层重构把
                # +1 挪进了 bump(), 这里再叠加就把每件多算一抽(页头均耗恒虚高 1.0)
                "actualDrawCount": int(suit.get("totalDrawNum", 0) or 0),
                "evolutionCount": evo_count,
                "evolutionTotal": evo_total,
                "isCollected": is_owned,
                "imgUrl": _get_img_url(suit),
                "timestamp": _get_timestamp(suit),
                "cloths": cloths_view,
            }
        )

    # 按时间戳排序(从新到旧)
    all_clothes.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    total_suits = len(all_clothes)
    effective_page_size = page_size if page_size and page_size > 0 else PAGE_SIZE
    total_pages = max(1, (total_suits + effective_page_size - 1) // effective_page_size)
    page = max(1, min(page, total_pages))
    clothes = all_clothes[(page - 1) * effective_page_size : page * effective_page_size]

    # 用户信息
    user_data = state.get("userData", {})
    user_info = {}
    if login_info:
        user_info = login_info.get("user_info", {})
    role_info = user_info.get("role", {})
    role_id = role_info.get("uid") or user_data.get("role_id", "")

    # 头像路径
    avatar_path_str = ""
    if get_user_dir_fn and role_id:
        avatar_path = get_user_dir_fn(str(role_id)) / "avatar.png"
        if avatar_path.exists():
            avatar_path_str = _to_local_file_url(avatar_path)
    if not avatar_path_str:
        avatar_url = role_info.get("avatar", "")
        if avatar_url:
            avatar_path_str = avatar_url

    # 卡池标签
    pool_labels = {
        "limited_5": "五星套装",
        "limited_8": "星冕套装",
        "limited_4": "四星套装",
        "permanent_5": "常驻五星套装",
        "permanent_4": "常驻四星套装",
    }
    pool_label = pool_labels.get(str(pool_type), "五星套装")
    pool_subtitles = {
        "limited_5": "五星限定典藏名录",
        "limited_8": "星冕限定典藏名录",
        "limited_4": "四星限定典藏名录",
        "permanent_5": "常驻五星典藏名录",
        "permanent_4": "常驻四星典藏名录",
    }
    pool_subtitle = pool_subtitles.get(str(pool_type), "五星限定典藏名录")

    # 统计信息(基于全部筛选结果, 不分页)
    owned_count = sum(1 for c in all_clothes if c.get("isCollected"))
    total_draws = sum(int(c.get("actualDrawCount", 0) or 0) for c in all_clothes)
    total_collected = sum(int(c.get("collectedCount", 0) or 0) for c in all_clothes)
    avg_draw = round(total_draws / total_collected, 1) if total_collected > 0 else 0
    total_evolutions = sum(int(c.get("evolutionCount", 0) or 0) for c in all_clothes)
    max_evolutions = sum(int(c.get("evolutionTotal", 0) or 0) for c in all_clothes)

    return {
        "nickname": role_info.get("nickname") or "未知",
        "role_id": role_id,
        "level": role_info.get("level") or user_data.get("level", 0),
        "avatar_path": avatar_path_str,
        "pool_type": pool_type,
        "pool_label": pool_label,
        "pool_subtitle": pool_subtitle,
        # 本期焦点: 当前页最新的套装(与典藏长廊第一张呼应, 图片随本页本地化)
        "spotlight": clothes[0] if clothes else None,
        "filter_mode": filter_mode,
        "page": page,
        "total_pages": total_pages,
        "owned_count": owned_count,
        "suit_count": total_suits,
        "total_draws": total_draws,
        "avg_draw": avg_draw,
        "total_collected": total_collected,
        "total_evolutions": total_evolutions,
        "max_evolutions": max_evolutions,
        "clothes": clothes,
        "icon_path": "images/icon",
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def _ai_return_wardrobe(context: dict) -> None:
    """提取衣橱筛选结果统计,通过 ai_return 返回给 AI 分析"""
    try:
        parts = [
            f"【无限暖暖 共鸣衣橱·{context.get('pool_label', '')}】{context.get('nickname', '')}",
            f"筛选({context.get('filter_mode', '')})共 {context.get('suit_count', 0)} 套,"
            f"已共鸣 {context.get('owned_count', 0)} 套,"
            f"当前第 {context.get('page', 1)}/{context.get('total_pages', 1)} 页",
            f"累计抽数 {context.get('total_draws', 0)}"
            f"  均抽 {context.get('avg_draw', 0)}"
            f"  进化 {context.get('total_evolutions', 0)}/"
            f"{context.get('max_evolutions', 0)}",
        ]
        for c in (context.get("clothes", []) or [])[:8]:
            status = "已共鸣" if c.get("isCollected") else "未齐"
            evo_total = int(c.get("evolutionTotal", 0) or 0)
            evo_part = f" 进化 {c.get('evolutionCount', 0)}/{evo_total}" if evo_total > 0 else ""
            parts.append(
                f"  - {c.get('subSuit', '?')}({c.get('level', '?')}星) {status}"
                f" 抽 {c.get('totalDrawNum', 0)} 次"
                f" 均抽 {c.get('avgDrawNum', 0)}"
                f" 已集 {c.get('ownedClothCount', 0)} 件{evo_part}"
            )
        ai_return("\n".join(parts))
    except Exception as e:
        logger.warning(f"[NIKIUID] ai_return 衣橱数据提取失败: {e}")


# 渲染结果缓存: 同一份数据 + 同一组参数直接复用上次图片
# (数据只在「刷新」时变, 同一页反复查看是最高频场景)
_RENDER_CACHE = TimedCache(timeout=300, maxsize=16)


def _render_cache_key(
    context: dict,
    template_name: str,
    pool_type: PoolType | str,
    filter_mode: WardrobeFilterMode,
    page: int,
    page_size: int | None,
    extra: str = "",
) -> str:
    """按「本页数据内容 + 全局统计 + 渲染参数」算缓存键(数据变了自然换键)。

    注意: 页头统计(套数/总抽数/已共鸣数)是按**全部**筛选结果算的, 不只当前页;
    只拿本页套装做键的话, 「本页没变但别的页变了」(比如在第 2 页又抽了几抽)
    会命中旧缓存, 页头数字就停留在旧值。统计字段必须一起进键。
    """
    payload = {
        "tpl": template_name,
        "pool": str(pool_type),
        "filter": filter_mode,
        "page": page,
        "size": page_size,
        "extra": extra,
        "who": [
            context.get("nickname"),
            context.get("role_id"),
            context.get("level"),
            context.get("avatar_path"),
        ],
        "stats": [
            context.get("owned_count"),
            context.get("suit_count"),
            context.get("total_draws"),
            context.get("avg_draw"),
            context.get("total_collected"),
            context.get("total_evolutions"),
            context.get("max_evolutions"),
            context.get("total_pages"),
        ],
        "suits": context.get("clothes", []),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def render_wardrobe_card(
    data: dict,
    pool_type: PoolType | str = "limited_5",
    login_info: dict | None = None,
    get_user_dir_fn: Any = None,
    render_fn: Any = None,
    filter_mode: WardrobeFilterMode = "owned",
    template_name: str = "wardrobe.html",
    page: int = 1,
    page_size: int | None = None,
    cache_tag: str = "",
) -> str | None:
    """渲染共鸣衣橱卡片

    Args:
        data: journal_data 字典
        pool_type: 卡池类型
        login_info: 登录信息
        get_user_dir_fn: 获取用户目录的函数
        render_fn: HTML 渲染函数，接收 (html_content, pool_type, num) 返回截图
        filter_mode: owned / all
        template_name: 模板文件名(默认旧版 wardrobe.html, 供 A/B 测试新模板)
        page: 页码
        page_size: 每页套装数(默认 PAGE_SIZE)

    Returns:
        截图文件路径，失败返回 None
    """
    try:
        context = build_wardrobe_context(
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

        # 数据已拿到、图片未生成,给 AI 注入文字摘要(普通触发时静默)
        _ai_return_wardrobe(context)

        # 同数据同参数直接复用上次图片(渲染是整套流程里最贵的一步)
        cache_key = _render_cache_key(context, template_name, pool_type, filter_mode, page, page_size, cache_tag)
        cached = _RENDER_CACHE.get(cache_key)
        if cached is not None:
            logger.info("[niki衣橱] 渲染缓存命中, 直接复用上次图片")
            return cached

        if template_name != "wardrobe.html":
            # 新模板: 单件图标本地化(转缩略图)
            await localize_images(context["clothes"])

        template = NIKI_TEMPLATES.get_template(template_name)
        html_content = template.render(**context)

        if render_fn:
            image = await render_fn(html_content, pool_type, context.get("suit_count", 0))
            if image:
                _RENDER_CACHE.set(cache_key, image)
            return image

        logger.warning("render_fn not provided, returning None")
        return None

    except Exception as e:
        logger.exception(f"渲染共鸣衣橱卡片失败: {e}")
        return None
