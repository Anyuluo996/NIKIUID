"""套装图片下载工具

复用 gsuid_core 内置的 download() 函数(httpx + aiofiles,带超时和日志),
替代原来手写的 aiohttp + 同步 open() 下载循环。
"""

from __future__ import annotations

import asyncio
from typing import Any
from pathlib import Path

from gsuid_core.logger import logger as _gscore_logger
from gsuid_core.utils.download_resource.download_file import download

from .utils import get_download_client

# 同时在下载的套装图数量(单张平均 1MB、最大近 8MB, 并发太高会挤占带宽)
_DOWNLOAD_CONCURRENCY = 8


def _default_logger():
    return _gscore_logger


async def download_suit_images(
    suit_card_list: list,
    images_dir: Path,
    fix_fn=None,
    log=_gscore_logger,
    limit: int = 50,
) -> dict[str, str]:
    """下载共鸣套装预览图。

    Args:
        suit_card_list: 共鸣套装列表,每项含 preview_image / suit_id
        images_dir: 图片保存目录
        fix_fn: 编码修正函数(可选)
        log: 日志记录器
        limit: 最多下载数量(防止一次性下载太多)

    Returns:
        {suit_id: 本地文件名} 映射
    """
    images_dir.mkdir(parents=True, exist_ok=True)
    name_to_path: dict[str, str] = {}
    pending: list[tuple[str, str, str]] = []  # (suit_id, url, local_name)

    for card in suit_card_list:
        if len(pending) >= limit:
            break
        if not isinstance(card, dict):
            continue

        preview_image = card.get("preview_image", "")
        suit_id = card.get("suit_id", "")
        if not preview_image or not suit_id:
            continue

        # URL 文件名(与 render_wardrobe_card 的推导保持一致)
        url_filename = preview_image.split("/")[-1]
        if fix_fn:
            url_filename = fix_fn(url_filename)

        # 本地文件名统一用 .png
        local_name = url_filename.rsplit(".", 1)[0] + ".png"
        local_path = images_dir / local_name

        # 已存在就跳过
        if local_path.exists():
            name_to_path[suit_id] = local_name
            continue

        pending.append((suit_id, preview_image, local_name))

    # 并发下载(串行的话 50 张大图要一张等一张, 首次刷新多等几十秒)
    sem = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)
    client = get_download_client()

    async def _one(suit_id: Any, url: str, local_name: str) -> None:
        async with sem:
            try:
                retcode = await download(url, images_dir, local_name, sess=client, tag="[NIKI]")
            except Exception as e:
                log.warning(f"套装 {suit_id} 下载异常: {e}")
                return
        if retcode == 200:
            name_to_path[suit_id] = local_name
        else:
            log.warning(f"套装 {suit_id} 下载失败: HTTP {retcode}")

    await asyncio.gather(*(_one(*item) for item in pending))

    log.info(f"[NIKI] 套装图片下载完成: {len(name_to_path)} 张")
    return name_to_path
