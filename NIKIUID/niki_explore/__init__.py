"""NIKIUID 探索统计命令。

- 探索 - 全部地图 × 道具的收集进度卡片(点位口径, 西西亚只出总进度)

额度来自大地图点位(免登录, 全局按天缓存); 已收集来自 map/user/info(需登录)。
西西亚不在大地图, 分子走手账缓存的 currency_total_45/44。
"""

from __future__ import annotations

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment

from ..utils.msgs import send_niki_notify
from ..utils.session import require_user
from ..utils.render_image import render_html_to_image
from ..utils.storage_cache import load_cached_data
from ..utils.render_explore_stats import _ai_return_explore, render_explore_card
from ..utils.resource.RESOURCE_PATH import USER_DATA_PATH
from ..utils.services.explore_stats_service import (
    get_explore_stats,
    format_explore_stats_text,
)

sv_niki_explore = SV("niki探索")

_EXPLORE_COMMANDS = ("探索", "ts")

# 西西亚分子在手账缓存里的键(item_id 45=奇想星 / 44=灵感露珠)
_XX_KEYS = ("currency_total_45", "currency_total_44")


async def _xixiya_from_cache(openid: str) -> dict | None:
    """手账缓存 → 西西亚分子; 没绑手账缓存时返回 None(卡片不出西西亚行)。"""
    try:
        cached = await load_cached_data(USER_DATA_PATH, openid, logger)
        user_data = ((cached or {}).get("journal_data") or {}).get("state", {}).get("userData", {})
        star = user_data.get(_XX_KEYS[0])
        dew = user_data.get(_XX_KEYS[1])
        if star is None and dew is None:
            return None
        return {"star": int(star or 0), "dew": int(dew or 0)}
    except Exception as e:
        logger.warning(f"[niki探索] 读取手账缓存失败: {e}")
        return None


@sv_niki_explore.on_fullmatch(_EXPLORE_COMMANDS, block=True)
@sv_niki_explore.on_command(
    _EXPLORE_COMMANDS,
    block=True,
    to_ai="""查询无限暖暖探索统计

    当用户问探索进度、收集进度、各地图资源收集情况、奇想星/露珠/宝箱收了多少时调用。
    需要用户已登录游戏账号(未登录会提示先发送 nk登录)。

    Args:
        text: 无需参数, 留空即可
    """,
)
async def niki_explore_cmd(bot: Bot, ev: Event):
    """nk探索 - 查看全部地图的道具收集进度(图片)"""
    user = await require_user(bot, ev)
    if user is None:
        return

    xixiya = await _xixiya_from_cache(user.openid)
    stats = await get_explore_stats(
        token=user.token,
        openid=user.openid,
        client_id=user.client_id,
        xixiya=xixiya,
    )
    if stats is None:
        await send_niki_notify(bot, ev, "探索数据获取失败, 请稍后再试")
        return

    _ai_return_explore(stats)

    image_bytes = await render_explore_card(
        stats,
        render_fn=lambda html: render_html_to_image(html),
    )
    if image_bytes:
        await bot.send(MessageSegment.image(image_bytes))
    else:
        await bot.send(format_explore_stats_text(stats))
