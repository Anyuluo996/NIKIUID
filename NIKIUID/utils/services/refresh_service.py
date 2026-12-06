"""数据刷新服务

登录成功或用户主动刷新时调用。完整流程:
1. 保存 token 到 NikiUser 表
2. 获取奇想手账数据
3. 保存 JSON 缓存到用户数据目录
4. 下载头像和套装图片
"""

from __future__ import annotations

import aiohttp

from gsuid_core.logger import logger

from ..utils import get_api_session
from ..database import NikiUser
from ..encoding import fix_encoding

# 套装图片目录(与衣橱渲染共用同一份原图缓存, 布局单点定义在 data_dirs)
from ..data_dirs import SUITS_DIR as IMAGES_DIR
from ..storage_cache import get_user_dir, save_cached_data
from ..storage_assets import download_suit_images
from .journal_service import JournalFetchError, fetch_journal_data
from ..resource.RESOURCE_PATH import USER_DATA_PATH


async def refresh_user_data(
    *,
    user_id: str,
    bot_id: str,
    token_info: dict,
    auto_refresh: bool = True,
) -> dict | None:
    """刷新用户数据

    Args:
        user_id: 聊天平台用户ID
        bot_id: 机器人ID
        token_info: 登录凭证(token、openid、client_id 等)
        auto_refresh: 是否自动获取数据;False 则只保存凭证

    Returns:
        包含 uid / nickname / level / success 等信息的字典。
        credential_saved 表示 token 是否已落库: False = 账号根本没绑上(落库失败),
        调用方必须按登录失败回报, 不能说成"凭证已保存但刷新失败"。
    """
    openid = str(token_info.get("openid", ""))
    token = str(token_info.get("token", ""))
    client_id = int(token_info.get("client_id", 1106) or 1106)
    area_id = int(token_info.get("area_id", 1) or 1)
    device_id = str(token_info.get("device_id", ""))

    if not openid or not token:
        logger.error("[refresh] token_info 缺少 openid 或 token")
        return {"success": False, "credential_saved": False, "refresh_status": "登录凭证不完整"}

    logger.debug(f"[refresh] user_id={user_id} openid={openid[:8]}***")

    result: dict = {
        "uid": "",
        "refresh_status": "",
        "success": False,
        "credential_saved": False,
    }

    # 1. 保存 token 到数据库。落库失败 = 账号没绑上(旧库 schema 不兼容 / 写超时 / 锁),
    #    如实回报失败并带上原因, 否则调用方会继续按"已登录"走下去
    try:
        await NikiUser.save_token(
            user_id=user_id,
            bot_id=bot_id,
            openid=openid,
            token=token,
            device_id=device_id,
            client_id=client_id,
            area_id=area_id,
        )
    except Exception as e:
        logger.exception(f"[refresh] token 落库失败 user_id={user_id} openid={openid[:8]}***: {e}")
        result["refresh_status"] = "登录凭证保存失败，请稍后重试"
        return result
    result["credential_saved"] = True

    if not auto_refresh:
        result["success"] = True
        result["refresh_status"] = "仅保存凭证"
        return result

    # 2. 获取数据(共鸣接口整体失败时抛 JournalFetchError, 旧缓存原样保留)
    try:
        data_result = await fetch_journal_data(
            token=token,
            openid=openid,
            client_id=client_id,
        )
    except JournalFetchError as e:
        result["refresh_status"] = f"数据刷新失败：{e.reason}"
        return result

    if not data_result:
        result["refresh_status"] = "数据刷新失败：token可能已过期或API返回空数据"
        return result

    # 3. 验证数据完整性
    journal_data = data_result.get("journal_data", {})
    login_info = data_result.get("login_info", {})
    user_info = login_info.get("user_info", {})
    role_info = user_info.get("role", {})
    state = journal_data.get("state", {})

    nickname = role_info.get("nickname") or state.get("userData", {}).get("nickname")
    # level 用 is None 判断,允许合法的 0 级
    role_level = role_info.get("level")
    level = role_level if role_level is not None else state.get("userData", {}).get("level")

    if not nickname or level is None:
        error_msg = []
        if not nickname:
            error_msg.append("无法获取用户昵称")
        if level is None:
            error_msg.append("无法获取用户等级")
        logger.error(f"数据刷新失败：{'; '.join(error_msg)}")
        result["refresh_status"] = f"数据刷新失败：{'; '.join(error_msg)}，请检查token是否有效或重新登录"
        return result

    # uid 用 or 链兜底: get("uid", default) 在 uid 显式为 null 时会返回 None → 目录名变成 "None",
    # 所有这类用户的头像都会写进同一个目录
    uid = str(role_info.get("uid") or state.get("userData", {}).get("role_id") or openid)

    # 保存 JSON 缓存(用 uid 作为目录名,openid 作为内部 platform_user_id)
    await save_cached_data(USER_DATA_PATH, uid, openid, data_result, logger)

    # 回写展示字段到数据库
    await NikiUser.update_profile(
        user_id=user_id,
        bot_id=bot_id,
        openid=openid,
        uid=uid,
        nickname=nickname,
        level=int(level) if level is not None else 0,
    )

    # 4. 下载头像
    try:
        avatar_url = role_info.get("avatar", "")
        if avatar_url and uid:
            user_dir = get_user_dir(USER_DATA_PATH, uid, create=True)
            avatar_path = user_dir / "avatar.png"
            async with get_api_session().get(avatar_url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status == 200:
                    avatar_path.write_bytes(await resp.read())
                    logger.info(f"头像已保存: {avatar_path}")
    except Exception as e:
        logger.warning(f"下载头像失败: {e}")

    # 5. 下载套装图片(统一存到 USER_DATA_PATH/suits)
    try:
        suit_card_list = state.get("suitCardListData", [])
        if suit_card_list:
            IMAGES_DIR.mkdir(parents=True, exist_ok=True)
            await download_suit_images(
                suit_card_list,
                IMAGES_DIR,
                fix_fn=fix_encoding,
                log=logger,
            )
    except Exception as e:
        logger.warning(f"下载套装图片失败: {e}")

    result["uid"] = uid
    result["success"] = True
    result["refresh_status"] = "数据已刷新"
    result["nickname"] = nickname or "未知"
    result["level"] = int(level or 0)
    return result
