"""NIKIUID 手账卡片命令: nk卡片 / nk kp。

抽卡视图族(nk抽卡/详情/页面)在本包 gacha_views.py, 底部以副作用导入注册。
"""

from __future__ import annotations

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment

from . import gacha_views  # noqa: F401  副作用: 注册 nk抽卡 触发器
from ..utils.msgs import CardMsg, CommonMsg, send_niki_notify
from ..utils.session import require_user
from ..utils.render_image import render_html_to_image
from ..utils.storage_cache import get_user_dir, load_cached_data
from ..niki_config.niki_config import NikiConfig
from ..utils.render_journal_card import render_journal_card
from ..utils.resource.RESOURCE_PATH import USER_DATA_PATH

sv_niki_card = SV("niki卡片")


@sv_niki_card.on_command(
    ("卡片", "kp"),
    block=True,
    to_ai="""查看无限暖暖奇想手账总览卡片

    当用户想看手账、游玩数据总览、收集进度统计、登录天数时调用。
    需要用户已登录(未登录会提示先发送 nk登录)。

    Args:
        text: 无需参数,留空即可
    """,
)
async def niki_card_cmd(bot: Bot, ev: Event):
    """niki卡片 - 查看奇想手账"""
    user = await require_user(bot, ev)
    if user is None:
        return

    # 用 openid(原 platform_user_id)查找缓存数据
    data = await load_cached_data(USER_DATA_PATH, user.openid, logger)
    if not data:
        await send_niki_notify(bot, ev, CommonMsg.not_logged_in(True))
        return

    await bot.send(f"[无限暖暖] {CardMsg.REFRESHING}", at_sender=bool(ev.group_id))

    uid = user.uid or user.openid
    user_dir = get_user_dir(USER_DATA_PATH, uid)

    max_width = float(NikiConfig.get_config("NikiRenderScale").data)

    image_bytes = await render_journal_card(
        data=data.get("journal_data", {}),
        login_info=data.get("login_info"),
        map_data=data.get("map_data"),
        get_user_dir_fn=lambda _uid: user_dir,
        render_fn=lambda html: render_html_to_image(html, user_data_dir=user_dir, max_width=max_width),
    )

    if image_bytes:
        await bot.send(MessageSegment.image(image_bytes))
    else:
        await send_niki_notify(bot, ev, CardMsg.LOAD_FAILED)
