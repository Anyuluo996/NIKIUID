"""NIKIUID 共鸣卡池日程命令。

- niki卡池 / nk卡池 / nkkl - 共鸣卡池日程卡片(进行中的限定卡池 + 倒计时 + 常驻 + 最近结束)
- niki卡池 往期 - 文本列出最近结束的卡池

数据来自 suit/list, 全服一致且不需要登录态, 所以没绑定账号也能查。
"""

from __future__ import annotations

import time

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment

from ..utils.render_image import render_html_to_image
from ..utils.render_pool_card import _ai_return_pool, render_pool_card
from ..utils.services.pool_service import (
    get_pool_schedule,
    format_history_text,
    format_schedule_text,
)

sv_niki_pool = SV("niki卡池")

_POOL_COMMANDS = ("卡池", "卡池日程", "共鸣卡池", "kl")

# 「nk卡池 往期」走文本列表; 其余参数忽略, 仍出日程卡片
_HISTORY_ARGS = ("往期", "历史", "结束", "列表", "history", "ls")

# 往期列表最多显示几期
_HISTORY_COUNT = 10


@sv_niki_pool.on_fullmatch(_POOL_COMMANDS, block=True)
@sv_niki_pool.on_command(
    _POOL_COMMANDS,
    block=True,
    to_ai="""查看无限暖暖共鸣卡池日程

    当用户问现在有什么卡池、卡池什么时候结束、限定池还剩多久、常驻池、最近结束的卡池时调用。
    不需要用户登录。

    Args:
        text: 可选。留空看进行中的卡池(含倒计时);"往期" 或 "历史" 列出最近结束的卡池
    """,
)
async def niki_pool_cmd(bot: Bot, ev: Event):
    """nk卡池 - 查看共鸣卡池日程"""
    arg = (ev.text or "").strip().lower()
    now = int(time.time())

    schedule = await get_pool_schedule(now=now)
    if schedule is None:
        await bot.send("卡池数据获取失败, 请稍后再试")
        return

    # 数据已拿到、图片未生成, 给 AI 注入文字摘要(普通触发时静默)
    _ai_return_pool(schedule, now)

    if arg in _HISTORY_ARGS:
        await bot.send(format_history_text(schedule, count=_HISTORY_COUNT))
        return

    image_bytes = await render_pool_card(
        schedule,
        render_fn=lambda html: render_html_to_image(html),
        now=now,
    )
    if image_bytes:
        await bot.send(MessageSegment.image(image_bytes))
    else:
        # 渲染失败退回文本, 信息不丢
        await bot.send(format_schedule_text(schedule, now))
