"""NIKIUID 运行指标: 注册到「core 状态」。

指标函数只读本地库和内存, 不调任何外部接口 —— core 状态 会并发 await 所有插件的指标,
一处慢就拖慢整张图(框架对单个指标有 35s 超时和异常兜底, 但不该靠它兜)。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from gsuid_core.status.plugin_status import register_status

from ..utils.database import NikiUser, NikiCredential
from ..niki_login.login_service import LOGIN_CACHE

ICON = Path(__file__).resolve().parents[2] / "ICON.png"


async def get_bound_accounts() -> int:
    """已绑定账号数(与 require_user 同口径: openid 与 token 都非空)。"""
    return await NikiUser.count_bound()


async def get_saved_credentials() -> int:
    """保存了登录凭证(可用于自动登录)的行数。"""
    return await NikiCredential.count_saved()


async def get_pending_logins() -> int:
    """等用户完成的网页登录会话数(pending / refreshing 都算)。"""
    return sum(
        1
        for _token, state in LOGIN_CACHE.items()
        if state and getattr(state, "status", None) not in {"success", "failed"}
    )


register_status(
    Image.open(ICON).convert("RGBA"),
    "NIKIUID",
    {
        "绑定账号": get_bound_accounts,
        "保存凭证": get_saved_credentials,
        "登录中": get_pending_logins,
    },
)
