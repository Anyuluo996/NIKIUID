"""NIKIUID 体力查询命令。

nk体力 / niki体力 - 查询活跃能量、朝夕心愿、派遣任务等日常进度。
数据来自 note/book/info 的 info_from_gm 字段。

模块分工: __init__ 只留命令注册与请求编排; 上下文构建/格式化/文字摘要
在 views.py(纯展示层, 不碰登录与网络)。
"""

from __future__ import annotations

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment

from .views import (
    DISPATCH_TOTAL_SECONDS,
    _format_dispatch,
    _ai_return_stamina,
    _build_stamina_context,
)
from ..utils.msgs import CommonMsg, send_niki_notify
from ..utils.session import require_user
from ..utils.render_image import render_html_to_image
from ..utils.storage_cache import get_user_dir, load_cached_data
from ..utils.resource.RESOURCE_PATH import (
    NIKI_TEMPLATES,
    USER_DATA_PATH,
)
from ..utils.services.stamina_service import fetch_realtime_stamina

sv_niki_stamina = SV("niki体力")

__all__ = [
    "DISPATCH_TOTAL_SECONDS",
    "_ai_return_stamina",
    "_build_stamina_context",
    "_format_dispatch",
    "niki_stamina_cmd",
]


@sv_niki_stamina.on_command(
    ("体力", "能量", "stamina", "energy", "tl"),
    block=True,
    to_ai="""查询无限暖暖活跃能量与日常进度

    当用户问体力/能量还剩多少、日常任务做没做完、派遣进度、星海周期塔时调用。
    需要用户已登录游戏账号(未登录会提示先发送 nk登录)。

    Args:
        text: 无需参数,留空即可
    """,
)
async def niki_stamina_cmd(bot: Bot, ev: Event):
    """nk体力 - 查询活跃能量、朝夕心愿、派遣等日常进度(图片)

    能量每 5 分钟恢复 1 点(前端公式实时计算),朝夕心愿每日 04:00 重置。
    每次都实时调 note/book/info + start_sync(需要游戏在线才会真正刷新)。
    token 过期(实时返回 None)时回退到缓存数据。
    """
    user = await require_user(bot, ev)
    if user is None:
        return

    # nickname/level 优先用数据库字段(刷新时会回写)
    cached_role: dict = {}

    # 1. 实时请求最新体力数据(会先调 start_sync 触发游戏上传,需要游戏在线)
    realtime = await fetch_realtime_stamina(
        token=user.token,
        openid=user.openid,
        client_id=user.client_id,
    )

    # 2. 实时失败时回退到缓存(token 过期会返回 None)
    if realtime is not None:
        user_data = realtime
        data_source = "实时"
    else:
        logger.warning(f"[niki体力] 实时获取失败,回退缓存 user_id={ev.user_id}")
        cached = await load_cached_data(USER_DATA_PATH, user.openid, logger)
        if not cached:
            await send_niki_notify(bot, ev, CommonMsg.not_logged_in(True))
            return
        journal_data = cached.get("journal_data", {})
        state = journal_data.get("state", {})
        user_data = state.get("userData", {})
        cached_role = cached.get("login_info", {}).get("user_info", {}).get("role", {})
        data_source = "缓存"

    uid = user.uid or user.openid
    user_dir = get_user_dir(USER_DATA_PATH, uid)
    avatar_file = user_dir / "avatar.png"

    # 3. 实时成功时: 昵称/等级/头像优先用数据库字段和本地文件, 只有缺了才回读缓存
    #    (缓存是整份手账 JSON, 以前每次查体力都要从库里读出来解析一遍)
    if realtime is not None and not (user.nickname and user.level and avatar_file.exists()):
        cached = await load_cached_data(USER_DATA_PATH, user.openid, logger)
        if cached:
            cached_role = cached.get("login_info", {}).get("user_info", {}).get("role", {})

    role = {
        "nickname": user.nickname or cached_role.get("nickname") or "搭配师",
        "level": user.level or cached_role.get("level", 0),
        "avatar": cached_role.get("avatar", ""),
    }

    logger.info(f"[niki体力] 渲染 user_id={ev.user_id} 来源={data_source} energy={user_data.get('energy')}")

    try:
        # 头像路径
        avatar_path = ""
        if avatar_file.exists():
            avatar_path = f"file:///{str(avatar_file.resolve()).replace(chr(92), '/')}"
        elif role.get("avatar"):
            avatar_path = role.get("avatar")

        ctx = _build_stamina_context(user_data, role, avatar_path)
        # 在卡片标题旁标注数据来源(实时/缓存)
        ctx["data_source"] = data_source

        # 数据已拿到、图片未生成,给 AI 注入文字摘要(普通触发时静默)
        _ai_return_stamina(ctx, data_source)

        html = NIKI_TEMPLATES.get_template("stamina.html").render(**ctx)
        img = await render_html_to_image(html, user_data_dir=user_dir, max_width=760.0)

        if img:
            await bot.send(MessageSegment.image(img))
        else:
            await send_niki_notify(bot, ev, "体力卡片渲染失败,请稍后再试")
    except Exception as e:
        logger.exception(f"[niki体力] 渲染失败: {e}")
        await send_niki_notify(bot, ev, "体力查询失败,请稍后再试")
