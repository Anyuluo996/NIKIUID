"""图标压缩服务: PNG 原图 → WebP 资产(网页 + 渲染两套缓存)。

抽卡页面的套装预览原图平均 630KB(最大 7.8MB), 一页全量 100+MB 会
打穿反代/CDN 回源(524/525/HTTP2 协议错误)。PNG 原图保留不动,
供 pytakumi 图片渲染管线使用。

两条资产链路, 互不干扰:
- 网页链路 (WEBP_*_DIR): 页面显示最大 54px(@2x 108px), cloth 128px /
  suit 192px, 文件名带 `_w边长` 段 —— 供 /niki/gacha/asset/* 路由
- 渲染链路 (THUMB_*_DIR): 320px, 供 HTML 截图渲染内联
  渲染端最大用到 150 CSS px(杂志名录焦点图), 2x 超采样后 300px 足够;
  直接内联原图会让单页 HTML 膨胀到 27MB, pytakumi 解码成为主要瓶颈。
"""

from __future__ import annotations

import os
import asyncio
import hashlib
import tempfile
from typing import Any
from pathlib import Path

from PIL import Image

from gsuid_core.logger import logger

from ..resource.RESOURCE_PATH import USER_DATA_PATH

# 页面最大显示 118px, 分享图 2x DPR → 236px, 256 留足余量
WEBP_MAX_SIDE = 256
WEBP_QUALITY = 80
_CONVERT_WORKERS = 8

# 渲染链路缩略图边长(覆盖 150 CSS px @2x = 300px 设备像素)
THUMB_MAX_SIDE = 320
# 单件图标只用到 44 CSS px @2x = 88px, 160px 留足余量, 体积约为 320px 的 1/4
THUMB_MAX_SIDE_CLOTHS = 160
THUMB_QUALITY = 80

# 内联前降采样阈值: 渲染视口最宽也就是 max_width 画布宽,
# 超过该边长的原图对渲染没有额外价值(静态背景图 1966x4096 → 1024)
INLINE_MAX_SIDE = 1024
INLINE_QUALITY = 82

# WebP 压缩缓存目录(与 PNG 原图目录分离, 文件名一一对应 xxx.png → xxx.webp)
WEBP_SUITS_DIR = USER_DATA_PATH / "webp" / "suits"
WEBP_CLOTHS_DIR = USER_DATA_PATH / "webp" / "cloths"

# 渲染用缩略图缓存目录(xxx.png → xxx.webp)
THUMB_SUITS_DIR = USER_DATA_PATH / "thumbs" / "suits"
THUMB_CLOTHS_DIR = USER_DATA_PATH / "thumbs" / "cloths"

# 渲染期临时降采样资产缓存(静态大图 → 小图)
RENDER_ASSET_CACHE_DIR = USER_DATA_PATH / "render_cache"


def png_name_of_url(url: str) -> str:
    """远程图标 URL → 本地 PNG 缓存文件名(与 download_blessing_icons 同规则)。

    反斜杠替换成下划线: URL 末段若被塞了 `..\\x.png` 之类的内容,
    直接拼路径会在 Windows 上越出缓存目录。
    """
    fname = url.split("/")[-1].replace("\\", "_")
    if not fname.endswith(".png"):
        fname += ".png"
    return fname


def webp_name(fname: str) -> str:
    """PNG 文件名 → WebP 资产名(xxx.png → xxx.webp)。"""
    return fname[:-4] + ".webp" if fname.endswith(".png") else fname + ".webp"


def thumb_name(fname: str, max_side: int) -> str:
    """PNG 文件名 → 渲染缩略图名(xxx.png → xxx_160.webp)。

    边长写进文件名: 同一张原图可能按不同边长各缓存一份(网页 256 / 渲染 320),
    不带尺寸后缀会互相覆盖, 且"更新即有效"的判断会误判为可复用。
    """
    stem = fname[:-4] if fname.endswith(".png") else fname
    return f"{stem}_{max_side}.webp"


def _atomic_save(im: Any, dst: Path, fmt: str, **kwargs: Any) -> None:
    """先写同目录临时文件再 os.replace 原子改名。

    多个用户同时请求会并发转同一张图, 直接写目标文件可能让别的协程
    读到半截 WebP(渲染直接失败)。临时文件 + 原子替换可避免。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dst.parent), prefix=f"{dst.stem}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        im.save(tmp_path, fmt, **kwargs)
        os.replace(tmp_path, dst)
    finally:
        tmp_path.unlink(missing_ok=True)


def convert_png_to_webp(
    src: Path,
    dst: Path,
    max_side: int = WEBP_MAX_SIDE,
    quality: int = WEBP_QUALITY,
) -> bool:
    """单张 PNG → WebP(等比缩到 max_side 内, 保留透明通道)。

    dst 已存在且不旧于 src 时直接复用; 源缺失/损坏返回 False。
    """
    if not src.is_file():
        return False
    if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
        return True
    try:
        with Image.open(src) as im:
            im = im.convert("RGBA")
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.LANCZOS)
            _atomic_save(im, dst, "WEBP", quality=quality, method=4)
        return True
    except Exception as e:
        logger.warning(f"[image] WebP 转换失败 {src.name}: {e}")
        return False


async def bulk_convert_webp(
    png_names: list[str],
    src_dir: Path,
    dst_dir: Path,
    concurrency: int = _CONVERT_WORKERS,
    log: Any = logger,
    max_side: int = WEBP_MAX_SIDE,
    quality: int = WEBP_QUALITY,
    name_fn: Any = webp_name,
) -> None:
    """并发批量转换(去重; 已存在且新鲜的秒回)。CPU 密集, 丢线程池执行。"""
    names = [n for n in dict.fromkeys(png_names) if n]
    if not names:
        return
    loop = asyncio.get_running_loop()
    sem = asyncio.Semaphore(concurrency)
    done = 0

    # 先在单个线程里批量 stat: 已新鲜的整批跳过 —— 逐文件一个 executor hop
    # + 3~4 次 stat 在缓存全热时是纯调度开销(全页 ~900 个文件时尤其明显)
    def _fresh_names() -> set[str]:
        fresh: set[str] = set()
        for n in names:
            src = src_dir / n
            dst = dst_dir / name_fn(n)
            try:
                if src.is_file() and dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
                    fresh.add(n)
            except OSError:
                pass
        return fresh

    fresh = await loop.run_in_executor(None, _fresh_names)
    done = len(fresh)

    async def _one(name: str) -> None:
        nonlocal done
        src = src_dir / name
        if not src.is_file():
            return
        async with sem:
            ok = await loop.run_in_executor(
                None,
                convert_png_to_webp,
                src,
                dst_dir / name_fn(name),
                max_side,
                quality,
            )
        if ok:
            done += 1

    await asyncio.gather(*(_one(n) for n in names if n not in fresh))
    log.info(f"[image] WebP 转换: {done}/{len(names)} ({src_dir.name}, {max_side}px)")


def prepare_inline_asset(src: Path, max_side: int = INLINE_MAX_SIDE) -> Path:
    """过大的本地图片先降采样再内联(静态背景 2MB JPEG → ~0.5MB WebP)。

    渲染视口宽度就是最终输出宽度, 元素再大也撑不破画布, 超大原图对
    渲染没有额外价值; 降采样后体积降一个数量级, 解码也更快。
    结果落盘缓存(按 路径+边长 命名), 跨进程复用。
    """
    try:
        with Image.open(src) as im:
            width, height = im.size
    except Exception as e:
        logger.warning(f"[image] 读取图片失败 {src.name}: {e}")
        return src

    if max(width, height) <= max_side:
        return src

    key = hashlib.md5(f"{src}|{max_side}".encode("utf-8")).hexdigest()[:12]
    dst = RENDER_ASSET_CACHE_DIR / f"{src.stem}_{max_side}_{key}.webp"
    if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
        return dst

    try:
        with Image.open(src) as im:
            im = im.convert("RGBA")
            im.thumbnail((max_side, max_side), Image.LANCZOS)
            _atomic_save(im, dst, "WEBP", quality=INLINE_QUALITY, method=4)
        logger.info(f"[image] 渲染降采样: {src.name} {width}x{height} → {max_side}px")
        return dst
    except Exception as e:
        logger.warning(f"[image] 渲染降采样失败 {src.name}: {e}")
        return src
