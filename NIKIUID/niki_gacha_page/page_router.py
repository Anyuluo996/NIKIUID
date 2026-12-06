"""抽卡页面: gsuid_core 内置 FastAPI 路由 + 临时 token 缓存。

参考 XutheringWavesUID wutheringwaves_gachalog/web_view.py 的本地模式与
ww-login /waves/gacha 协议(数据带 TTL, 资产固定路径长缓存):

- 命令 nk抽卡页面 → 构建 payload → PAGE_CACHE(600s) → 返回 /niki/gacha/{token}
- GET /niki/gacha/{token}                页面(no-store)
- GET /niki/gacha/{token}/data           全量抽取数据(no-store, gzip 协商)
- GET /niki/gacha/{token}/suit/{id}      未抽取套装逐件明细(no-store, 惰性下发)
- GET /niki/gacha/asset/cloth/{fname}    单件图标(128px, 固定路径, max-age 7 天)
- GET /niki/gacha/asset/suit/{fname}     套装预览(192px, 固定路径, max-age 7 天)
- GET /niki/gacha/asset/icon/{fname}     星级等模板内置图标(随插件分发, max-age 7 天)
- GET /niki/gacha/asset/avatar/{uid}.png 用户头像(max-age 1 天)

静态资产按内容文件名固定路径, 跨 token / 跨用户可命中浏览器与反代缓存;
页面与数据仅 10 分钟有效, 与登录链接口径一致。资产名带尺寸段(xxx_128.webp),
换缩档不撞旧缓存。

页面图标一律走 WebP 压缩缓存(image_service): 原图最大 7.8MB,
页面显示只有 64~118px, 全量 PNG 会打穿反代/CDN 回源; .png 请求
仍回原图目录(兼容已缓存的旧页面)。
"""

from __future__ import annotations

import re
import gzip
import json
import base64
import asyncio
import secrets
from typing import Any, Callable
from pathlib import Path
from datetime import datetime
from urllib.parse import quote

from fastapi import Request
from starlette.responses import Response, FileResponse, HTMLResponse, JSONResponse

from gsuid_core.logger import logger
from gsuid_core.web_app import app

from . import external_push
from ..utils.cache import TimedCache
from ..niki_login.transport import TransportError
from ..niki_config.niki_config import NikiConfig
from ..niki_login.login_service import LoginUrlUnavailable, _login_page_url
from ..utils.render_wardrobe_card import (
    SUITS_DIR,
    CLOTHS_DIR,
    build_wardrobe_context,
)
from ..utils.resource.RESOURCE_PATH import TEMPLATE_PATH, NIKI_TEMPLATES, USER_DATA_PATH
from ..utils.services.image_service import (
    WEBP_SUITS_DIR,
    WEBP_CLOTHS_DIR,
    png_name_of_url,
    bulk_convert_webp,
    convert_png_to_webp,
)
from ..utils.services.blessing_service import bulk_download_icons

GACHA_PAGE_TTL = 600  # 10 分钟, 与登录链接一致

_PAGE_CACHE = TimedCache(timeout=GACHA_PAGE_TTL, maxsize=500)
_DETAIL_CACHE = TimedCache(timeout=GACHA_PAGE_TTL, maxsize=500)
# "{token}:gz"/"{token}:raw" → 序列化(+gzip)好的 /data 响应体。
# payload 在 token 生命周期内不可变, 序列化与压缩只算一次。
_WIRE_CACHE = TimedCache(timeout=GACHA_PAGE_TTL, maxsize=1000)
# 模板名 → (模板 mtime, 渲染好的静态页壳 HTML); mtime 变了(开发期改模板)自动重渲染。
_SHELL_CACHE: dict[str, tuple[float, str]] = {}

# 页面图标缩档: 显示最大 54px(@2x=108px), 128/192 足够, 比 256px 档小约 3 倍
PAGE_CLOTH_MAX_SIDE = 128
PAGE_SUIT_MAX_SIDE = 192

# (cardType, level) → (key, 标签, 副标题); cardType: 1 常驻 / 2 限定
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


# ----------------------------- payload 构建 -----------------------------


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


async def _gacha_page_url() -> str:
    """本地模式抽卡页面对外地址:优先 NikiGachaUrl,留空沿用登录页 URL。"""
    url = str(NikiConfig.get_config("NikiGachaUrl").data).strip()
    if url:
        # 配了尾斜杠会拼出 //niki/gacha/... (路由 404),统一去掉
        url = url if url.startswith(("http://", "https://")) else f"https://{url}"
        return url.rstrip("/")
    return await _login_page_url()


def _external_transport() -> bool:
    """是否走外置 niki-login(http_poll / sse / ws)。"""
    return str(NikiConfig.get_config("NikiLoginTransport").data).strip() not in {"", "local"}


async def _create_gacha_page_external(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
) -> tuple[bool, str]:
    """外置模式:payload + 资产清单 + 头像推给 niki-login,链接统一无实例前缀。

    bot 侧不下载/转换/上传任何资产文件:payload 用相对资产 URL,
    清单(key → 官方 CDN 源 URL)随 push 带上,缺失项由服务端后台自拉取转 webp。
    """
    base_url = str(NikiConfig.get_config("NikiLoginUrl").data).strip()
    if not base_url:
        return False, "抽卡页面生成失败：外置模式下需配置「登录页面URL」(niki-login 服务地址)，请管理员填写后重试"

    sources: dict[str, str] = {}
    details: dict[str, list[dict[str, Any]]] = {}
    try:
        payload = await build_page_payload(
            data, login_info, get_user_dir_fn, "", preheat=False, collect_sources=sources, collect_details=details
        )
    except Exception as e:
        logger.exception(f"[niki抽卡页面] 生成失败: {e}")
        return False, "抽卡页面生成失败, 请稍后再试"
    if payload is None:
        return False, "暂无套装数据可展示, 请先发送 nk刷新 更新数据"

    # 头像: 用户数据目录里的单个小文件, 直传字节(服务端无从拉取)
    avatar_b64 = ""
    uid = str((payload.get("base", {}) or {}).get("uid", "") or "")
    if uid.isdigit():
        avatar_file = USER_DATA_PATH / uid / "avatar.png"
        if avatar_file.is_file():
            avatar_b64 = base64.b64encode(await asyncio.to_thread(avatar_file.read_bytes)).decode()

    token = secrets.token_urlsafe(16)
    try:
        pull_queued = await external_push.push_page(
            base_url, token, payload, sources=sources, avatar_b64=avatar_b64, details=details
        )
    except TransportError as e:
        logger.warning(f"[niki抽卡页面] 外置推送失败: {e}")
        return False, "抽卡页面服务暂不可用, 请稍后再试"
    if pull_queued:
        logger.info(f"[niki抽卡页面] 服务端待自拉取资产 {pull_queued} 个(token={token[:6]}***)")

    url = f"{base_url.rstrip('/')}/niki/gacha/{token}"
    logger.info(f"[niki抽卡页面] 已推送 token={token[:6]}*** pools={len(payload['pools'])}")
    return True, (
        f"抽卡页面已生成(10分钟内有效):\n{url}\n"
        "网页内可按卡池分栏、状态筛选、多维度排序、弹窗查看单件明细并导出衣橱分享图"
    )


async def _create_local_page_token(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
    log_tag: str,
) -> tuple[bool, tuple[str, str, int] | str]:
    """构建本地临时页面 payload 并缓存 token, 返回 (True, (base_url, token, pool_count)) 或 (False, err_msg)。"""
    details: dict[str, list[dict[str, Any]]] = {}
    try:
        base_url = (await _gacha_page_url()).rstrip("/")
        payload = await build_page_payload(data, login_info, get_user_dir_fn, base_url, collect_details=details)
    except LoginUrlUnavailable:
        # 抽卡页面和登录页共用同一个对外地址, 没配就都不生成
        return False, "抽卡页面生成失败：插件未配置「登录页面URL」，请管理员在 Core 控制台 NIKIUID 配置里填写后重试"
    except Exception as e:
        logger.exception(f"[{log_tag}] 生成失败: {e}")
        return False, "抽卡页面生成失败, 请稍后再试"

    if payload is None:
        return False, "暂无套装数据可展示, 请先发送 nk刷新 更新数据"

    token = secrets.token_urlsafe(16)
    _PAGE_CACHE.set(token, payload)
    _DETAIL_CACHE.set(token, details)
    return True, (base_url, token, len(payload["pools"]))


async def create_gacha_page(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
) -> tuple[bool, str]:
    """生成临时页面: 外置模式推共享服务, 本地模式走 Core 路由。"""
    if _external_transport():
        return await _create_gacha_page_external(data, login_info, get_user_dir_fn)

    ok, res = await _create_local_page_token(data, login_info, get_user_dir_fn, "niki抽卡页面")
    if not ok:
        return False, str(res)
    base_url, token, pool_count = res  # type: ignore[misc]
    url = f"{base_url}/niki/gacha/{token}"
    logger.info(f"[niki抽卡页面] 已生成 token={token[:6]}*** pools={pool_count}")
    return True, (
        f"抽卡页面已生成(10分钟内有效):\n{url}\n"
        "网页内可按卡池分栏、状态筛选、多维度排序、弹窗查看单件明细并导出衣橱分享图"
    )


# ----------------------------- 路由 -----------------------------

_EXPIRED_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>页面已过期</title>
<style>
html,body{height:100%;margin:0;background:#efeadb;color:#2e2a22;
font-family:"Noto Serif SC","Source Han Serif SC","STSong","SimSun",serif;
display:flex;align-items:center;justify-content:center;}
.box{padding:34px 40px;border:1px solid #d9cfb4;background:#f9f6ec;max-width:420px;text-align:center;}
h1{font-size:20px;margin:0 0 10px;letter-spacing:4px;}
p{font-size:13px;color:#9a8c6a;line-height:1.8;margin:6px 0;}
code{background:#ece5d2;padding:2px 8px;border-radius:4px;}
</style></head>
<body><div class="box"><h1>页面已过期或不存在</h1>
<p>抽卡页面链接仅在 10 分钟内有效。</p>
<p>请重新发送 <code>nk抽卡页面</code> 获取新链接。</p></div></body></html>"""


def _safe_fname(fname: str) -> bool:
    return (
        bool(fname)
        and len(fname) <= 120
        # 控制字符/空字节(%00)会让后面的 is_file() 直接抛异常变成 500
        and fname.isprintable()
        and "/" not in fname
        and "\\" not in fname
        and ".." not in fname
        # 拒绝盘符相对路径(Windows 下 "C:x" 会在 joinpath 时替换基目录)
        and ":" not in fname
    )


_SIZE_SUFFIX_RE = re.compile(r"_w(\d+)\.webp\Z")


def _png_name_of_asset(fname: str) -> tuple[str, int]:
    """资产名 → (PNG 原图名, 目标边长); 无尺寸段的旧名按 256 兜底。"""
    m = _SIZE_SUFFIX_RE.search(fname)
    if not m:
        return fname[:-5] + ".png", 256
    side = min(512, max(32, int(m.group(1))))
    stem = fname[: len(fname) - len(m.group(0))]
    return stem + ".png", side


async def _serve_icon(fname: str, src_dir: Path, webp_dir: Path) -> FileResponse | JSONResponse:
    """页面图标: .webp 走压缩缓存(缺则现场转换), 其余回原图目录。"""
    if not _safe_fname(fname):
        return JSONResponse({"error": "bad_request"}, status_code=400)
    if fname.endswith(".webp"):
        path = webp_dir / fname
        if not path.is_file():
            # 按需兜底: 预转换漏掉的(如下载晚于转换)现场补一张
            png_name, side = _png_name_of_asset(fname)
            src = src_dir / png_name
            if not src.is_file():
                return JSONResponse({"error": "not_found"}, status_code=404)
            if not await asyncio.to_thread(convert_png_to_webp, src, path, side):
                return JSONResponse({"error": "convert_failed"}, status_code=404)
        return FileResponse(
            path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=604800"},
        )
    path = src_dir / fname
    if not path.is_file():
        return JSONResponse({"error": "not_found"}, status_code=404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/niki/gacha/asset/cloth/{fname}")
async def niki_gacha_asset_cloth(fname: str):
    """单件图标(WebP 压缩资产, 固定路径长缓存; .png 兼容旧页面)。"""
    return await _serve_icon(fname, CLOTHS_DIR, WEBP_CLOTHS_DIR)


@app.get("/niki/gacha/asset/suit/{fname}")
async def niki_gacha_asset_suit(fname: str):
    """套装预览图(WebP 压缩资产, 固定路径长缓存; .png 兼容旧页面)。"""
    return await _serve_icon(fname, SUITS_DIR, WEBP_SUITS_DIR)


@app.get("/niki/gacha/asset/icon/{fname}")
async def niki_gacha_asset_icon(fname: str):
    """星级等模板内置图标(随插件分发的只读资产, 固定路径长缓存)。"""
    if not _safe_fname(fname) or not fname.lower().endswith((".webp", ".png")):
        return JSONResponse({"error": "bad_request"}, status_code=400)
    path = TEMPLATE_PATH / "images" / "icon" / fname
    if not path.is_file():
        return JSONResponse({"error": "not_found"}, status_code=404)
    return FileResponse(
        path,
        media_type="image/webp" if fname.lower().endswith(".webp") else "image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/niki/gacha/asset/avatar/{uid}.png")
async def niki_gacha_asset_avatar(uid: str):
    """用户头像(按 uid 固定路径)。"""
    if not uid.isdigit() or len(uid) > 20:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    path = USER_DATA_PATH / uid / "avatar.png"
    if not path.is_file():
        return JSONResponse({"error": "not_found"}, status_code=404)
    return FileResponse(
        path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}


def _json_maybe_gzip(request: Request, payload: dict, wire_key: str | None = None) -> Response:
    """JSON 紧凑序列化 + 按协商压缩; 只作用于 /data 类大响应, 不动全局中间件。

    wire_key 非空时, 序列化/压缩结果按 key 复用(payload 不可变, 每视图重算纯属浪费)。
    """
    if wire_key is not None:
        want_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
        cached = _WIRE_CACHE.get(f"{wire_key}:{'gz' if want_gzip else 'raw'}")
        if cached is not None:
            headers = dict(_NO_STORE_HEADERS)
            if want_gzip:
                headers["Content-Encoding"] = "gzip"
            return Response(cached, media_type="application/json", headers=headers)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = dict(_NO_STORE_HEADERS)
    if len(body) > 1024 and "gzip" in request.headers.get("accept-encoding", "").lower():
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    if wire_key is not None:
        _WIRE_CACHE.set(f"{wire_key}:{'gz' if headers.get('Content-Encoding') else 'raw'}", body)
    return Response(body, media_type="application/json", headers=headers)


@app.get("/niki/gacha/{token}/data")
async def niki_gacha_page_data(token: str, request: Request):
    """网页拉取全量抽取数据(no-store 头; 服务端序列化+gzip 按 token 复用)。"""
    payload = _PAGE_CACHE.get(token)
    if payload is None:
        return JSONResponse(
            {"error": "expired"},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    return _json_maybe_gzip(request, payload, wire_key=token)


@app.get("/niki/gacha/{token}/suit/{sid}")
async def niki_gacha_page_suit(token: str, sid: str, request: Request):
    """未抽取套装的逐件明细(payload 里省略, 按需下发)。"""
    if not sid.isdigit() or _PAGE_CACHE.get(token) is None:
        return JSONResponse({"error": "expired"}, status_code=404, headers={"Cache-Control": "no-store"})
    cloths = (_DETAIL_CACHE.get(token) or {}).get(sid)
    if cloths is None:
        return JSONResponse({"error": "not_found"}, status_code=404, headers={"Cache-Control": "no-store"})
    return _json_maybe_gzip(request, {"cloths": cloths})


def _render_cached_page(token: str, template_name: str, log_tag: str) -> HTMLResponse:
    """按 token 渲染缓存页面(过期返回 _EXPIRED_HTML, 禁止缓存)。

    页壳模板不含任何上下文变量, 输出与 token 无关 —— 按模板 mtime 复用渲染结果。
    """
    if _PAGE_CACHE.get(token) is None:
        return HTMLResponse(_EXPIRED_HTML, headers={"Cache-Control": "no-store"})
    try:
        tpl = NIKI_TEMPLATES.get_template(template_name)
        mtime = Path(tpl.filename).stat().st_mtime
        cached = _SHELL_CACHE.get(template_name)
        if cached is None or cached[0] != mtime:
            cached = (mtime, tpl.render())
            _SHELL_CACHE[template_name] = cached
        html = cached[1]
    except Exception as e:
        logger.exception(f"[{log_tag}] 模板渲染失败: {e}")
        return HTMLResponse("<h1>template error</h1>", status_code=500)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/niki/gacha/{token}", response_class=HTMLResponse)
async def niki_gacha_page_index(token: str):
    """抽卡页面(含一次性 token, 禁止缓存)。"""
    return _render_cached_page(token, "niki_gacha_page_prism.html", "niki抽卡页面")
