"""日历命令 — 查看无限暖暖版本内容一览图片。

从 NIKIUID-calendar 仓库拉取 manifest.json,
展示指定版本的图片(活动日历/新套装/新玩法等)。

命令:
  nk日历          — 最新版本
  nk日历 2.7      — 指定版本
  nk日历 列表     — 列出所有可用版本
"""

from __future__ import annotations

import json

import aiohttp

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment
from gsuid_core.ai_core.trigger_bridge import ai_return

from ..utils.cache import TimedCache
from ..utils.utils import get_api_session
from ..utils.data_dirs import CALENDAR_CACHE_DIR as CACHE_DIR

sv_niki_calendar = SV("niki日历")

# NIKIUID-calendar 仓库的 raw URL(CNB,中国可直连)
# GitHub 仓库(https://github.com/Anyuluo996/NIKIUID-calendar)也同步,但 CNB 在国内更快
CALENDAR_SLUG = "anyuluo/NIKIUID-calendar"
RAW_BASE = f"https://cnb.cool/{CALENDAR_SLUG}/-/git/raw/main"
MANIFEST_URL = f"{RAW_BASE}/manifest.json"

# 本地缓存目录 CACHE_DIR: 布局单点定义在 utils.data_dirs(导入见文件头)

# manifest 进程内缓存(每天最多变几次)
_MANIFEST_CACHE = TimedCache(timeout=600, maxsize=4)


async def _fetch_manifest() -> dict | None:
    """拉取远程 manifest.json(进程内缓存 10 分钟, 不必每次 nk日历 都先打一趟网络)。"""
    cached = _MANIFEST_CACHE.get("manifest")
    if cached is not None:
        return cached
    try:
        async with get_api_session().get(MANIFEST_URL, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                logger.warning(f"[niki日历] manifest 拉取失败: HTTP {resp.status}")
                return None
            text = await resp.text()
        manifest = json.loads(text)
        _MANIFEST_CACHE.set("manifest", manifest)
        return manifest
    except Exception as e:
        logger.warning(f"[niki日历] manifest 拉取异常: {e}")
        return None


async def _download_image(version: str, filename: str) -> bytes | None:
    """下载单张图片,带本地缓存。"""
    local_path = CACHE_DIR / version / filename
    if local_path.exists() and local_path.stat().st_size > 0:
        return local_path.read_bytes()

    url = f"{RAW_BASE}/images/{version}/{filename}"
    try:
        async with get_api_session().get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                logger.warning(f"[niki日历] 图片下载失败 {filename}: HTTP {resp.status}")
                return None
            data = await resp.read()

        # 写入缓存
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(data)
        return data
    except Exception as e:
        logger.warning(f"[niki日历] 图片下载异常 {filename}: {e}")
        return None


def _find_version(manifest: dict, query: str) -> dict | None:
    """从 manifest 找指定版本。支持精确匹配和模糊匹配。"""
    versions = manifest.get("versions", [])
    # 精确匹配
    for v in versions:
        if v["version"] == query:
            return v
    # 模糊匹配(包含)
    for v in versions:
        if query in v["version"]:
            return v
    return None


def _ai_return_calendar(version_data: dict, query: str) -> None:
    """提取版本清单信息,通过 ai_return 返回给 AI 分析"""
    try:
        images = version_data.get("images", []) or []
        titles = [str(i.get("title", "") or i.get("filename", "")) for i in images if isinstance(i, dict)]
        parts = [
            f"【无限暖暖 版本日历】v{version_data.get('version', '?')} (发布 {version_data.get('publish_date', '?')})",
            f"共 {len(images)} 张一览图,已作为图片资源返回",
        ]
        if titles:
            parts.append("内容: " + "、".join(titles[:10]))
        if query:
            parts.append(f"查询词: {query}")
        ai_return("\n".join(parts))
    except Exception as e:
        logger.warning(f"[NIKIUID] ai_return 日历数据提取失败: {e}")


@sv_niki_calendar.on_fullmatch(("日历", "calendar", "rl"), block=True)
@sv_niki_calendar.on_command(
    ("日历", "calendar", "rl"),
    block=True,
    to_ai="""查看无限暖暖版本内容一览图

    当用户问版本活动日历、新版本内容、活动时间、新套装时调用。

    Args:
        text: 可选。留空看最新版本;"列表" 列出全部可用版本;
              版本号看指定版本,例如 "2.7"
    """,
)
async def niki_calendar_cmd(bot: Bot, ev: Event):
    """nk日历 - 查看版本内容一览图片(活动日历/新套装/新玩法)"""
    query = ev.text.strip()

    # 拉取 manifest(静默,不发提示文本)
    manifest = await _fetch_manifest()
    if not manifest:
        await bot.send("日历数据获取失败,请稍后重试")
        return

    versions = manifest.get("versions", [])

    # 列表模式
    if query in ("列表", "list", "所有", "全部", "all"):
        if not versions:
            await bot.send("暂无版本数据")
            return
        lines = ["📋 可用版本列表:\n"]
        for v in versions:
            img_count = len(v.get("images", []))
            lines.append(f"  v{v['version']} ({v.get('publish_date', '')}) — {img_count}图")
        lines.append(f"\n最新: v{manifest.get('latest_version', '?')}")
        lines.append("使用: nk日历 版本号(如 nk日历 2.7)")
        await bot.send("\n".join(lines))
        return

    # 确定要展示的版本:无参数时用 latest_version 精确匹配(而非 versions[0])
    if not query:
        latest = manifest.get("latest_version", "")
        version_data = None
        if latest:
            for v in versions:
                if v["version"] == latest:
                    version_data = v
                    break
        if version_data is None and versions:
            version_data = versions[0]
    else:
        version_data = _find_version(manifest, query)

    if version_data is None:
        available = ", ".join(v["version"] for v in versions[:8])
        await bot.send(f"未找到版本「{query}」,可用版本: {available}")
        return

    images = version_data.get("images", [])
    if not images:
        await bot.send(f"v{version_data['version']} 暂无图片内容")
        return

    # 版本清单信息注入给 AI;图片随后作为资源 ID 返回
    _ai_return_calendar(version_data, query)

    # 只发图片,不发标题/数量等文本
    ver = version_data["version"]
    for img_info in images:
        filename = img_info["filename"]
        data = await _download_image(ver, filename)
        if data:
            await bot.send(MessageSegment.image(data))
        else:
            await bot.send(f"⚠️ 图片加载失败: {filename}")
