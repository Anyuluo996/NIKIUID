"""抽卡页面静态资产路由: 单件/套装/星级图标/头像。

.webp 走压缩缓存(缺则现场转换), 其余回原图目录; 固定路径 + 7 天浏览器缓存。
"""

from __future__ import annotations

import re
import asyncio
from pathlib import Path

from starlette.responses import FileResponse, JSONResponse

from gsuid_core.web_app import app

from ..utils.render_wardrobe_card import (
    SUITS_DIR,
    CLOTHS_DIR,
)
from ..utils.resource.RESOURCE_PATH import TEMPLATE_PATH, USER_DATA_PATH
from ..utils.services.image_service import (
    WEBP_SUITS_DIR,
    WEBP_CLOTHS_DIR,
    convert_png_to_webp,
)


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
