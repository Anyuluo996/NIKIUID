"""NIKIUID 刷新命令。

重新拉取奇想手账数据并更新本地缓存。token 过期时会提示重新登录。
"""

from __future__ import annotations

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event

from ..utils.msgs import RefreshMsg, send_niki_notify
from ..utils.session import require_user
from ..utils.services.refresh_service import refresh_user_data

sv_niki_refresh = SV("niki刷新")


@sv_niki_refresh.on_command(
    ("刷新", "sx", "sync", "更新"),
    block=True,
    to_ai="""刷新无限暖暖手账数据

    当用户说刷新数据、同步最新数据、更新手账时调用;
    其他查询工具提示数据过旧时也可先调用本工具。

    Args:
        text: 无需参数,留空即可
    """,
)
async def niki_refresh_cmd(bot: Bot, ev: Event):
    """niki刷新 / nk刷新 / nk更新 - 重新拉取奇想手账数据"""
    user = await require_user(bot, ev)
    if user is None:
        return

    await bot.send(f"[无限暖暖] {RefreshMsg.REFRESHING}", at_sender=bool(ev.group_id))

    token_info = {
        "token": user.token,
        "openid": user.openid,
        "client_id": user.client_id,
        "area_id": user.area_id,
        "device_id": user.device_id,
    }

    try:
        result = await refresh_user_data(
            user_id=ev.user_id,
            bot_id=ev.bot_id,
            token_info=token_info,
            auto_refresh=True,
        )
    except Exception as e:
        logger.exception(f"[niki刷新] 刷新异常 user_id={ev.user_id}: {e}")
        await send_niki_notify(bot, ev, RefreshMsg.FAILED)
        return

    if result is None or not result.get("success"):
        # 把具体原因带给用户(接口异常 / token 失效 / 凭证落库失败), 而不是一律说 token 过期
        await send_niki_notify(bot, ev, RefreshMsg.failed(result or {}))
        return

    nickname = result.get("nickname") or "未知"
    level = result.get("level") or 0
    await send_niki_notify(bot, ev, RefreshMsg.success(nickname, level))
