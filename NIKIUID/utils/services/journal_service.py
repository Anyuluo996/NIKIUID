"""奇想手账数据获取服务"""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from gsuid_core.logger import logger

from ..utils import get_api_session
from ..constants import CLIENT_ID, MYL_API_BASE
from ..auth.passport import myl_sign_params
from .explore_service import fetch_resource_map, fetch_explore_res_max
from .resonance_service import fetch_resonance_with_api

# 落库时从 resonance_data 里保留的键 —— 渲染层只读这两个(衣橱 ownedSuitIds / 手账 poolStats)
_RESONANCE_CACHE_KEYS = ("ownedSuitIds", "poolStats")


class JournalFetchError(Exception):
    """数据拉取失败, `reason` 是可以直接展示给用户的原因。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _fetch_user_info(session: aiohttp.ClientSession, base_params: dict[str, Any]) -> dict[str, Any]:
    """用户信息(get), 失败返回空字典。"""
    api_url = f"{MYL_API_BASE}/v1/strategy/user/info/get"
    api_data = myl_sign_params(base_params.copy())
    try:
        async with session.post(api_url, json=api_data, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                logger.error(f"用户信息API返回非200状态: {resp.status}")
                return {}
            result = await resp.json()
            logger.debug(f"[niki] 用户信息 API 响应: {result}")
            if result.get("code") == 0 and result.get("data"):
                return result["data"]
            error_code = result.get("code", -1)
            error_info = result.get("info", "Unknown error")
            logger.error(f"用户信息API返回错误: code={error_code}, info={error_info}")
    except Exception as e:
        logger.warning(f"获取用户信息API失败: {e}")
    return {}


async def _fetch_map_data(session: aiohttp.ClientSession, base_params: dict[str, Any]) -> dict[str, Any]:
    """地图用户数据 + 各类收集物总量(catalog), 失败的部分为空。"""
    map_data: dict[str, Any] = {}
    try:
        map_api_url = f"{MYL_API_BASE}/v1/strategy/map/user/info"
        map_api_data = myl_sign_params(base_params.copy())
        async with session.post(
            map_api_url,
            json=map_api_data,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status == 200:
                map_result = await resp.json()
                logger.debug(f"[niki] 地图 API 响应: {map_result}")
                if map_result.get("code") == 0:
                    map_data = map_result.get("data") or {}
    except Exception as e:
        logger.warning(f"获取地图API失败: {e}")

    try:
        catalog_api_url = f"{MYL_API_BASE}/v1/strategy/map/catalog/list"
        catalog_api_data = myl_sign_params(base_params.copy())
        async with session.post(
            catalog_api_url,
            json=catalog_api_data,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status == 200:
                catalog_result = await resp.json()
                if catalog_result.get("code") == 0:
                    map_data["__catalog"] = catalog_result.get("data", {})
    except Exception as e:
        logger.warning(f"获取地图目录API失败: {e}")
    return map_data


async def _fetch_resonance(token: str, openid: str, cid: int) -> dict[str, Any] | None:
    """共鸣数据(suit/list + note/book/info), 失败返回 None。"""
    try:
        return await fetch_resonance_with_api(token, openid, cid)
    except Exception as e:
        logger.warning(f"获取共鸣数据失败: {e}")
        return None


async def _fetch_resource_map(token: str, openid: str, cid: int, map_data: dict[str, Any]) -> dict[str, Any]:
    """探索总览分子(万相境/丹青屿刷点聚合), 失败返回空字典。"""
    try:
        return await fetch_resource_map(token, openid, cid, map_user_info=map_data)
    except Exception as e:
        logger.warning(f"获取 resourceMap 失败: {e}")
        return {}


async def fetch_journal_data(
    token: str,
    openid: str,
    client_id: int | None = None,
) -> dict | None:
    """使用 token 获取完整奇想手账数据

    Args:
        token: 登录 token
        openid: 用户 openid
        client_id: 客户端ID（默认 CLIENT_ID）

    Returns:
        包含 journal_data、login_info、map_data 的字典，失败返回 None;
        共鸣接口整体失败时抛 JournalFetchError(调用方按刷新失败处理, 不要覆盖旧缓存)
    """
    cid = client_id or CLIENT_ID

    if not token or not openid:
        logger.error("token 或 openid 为空")
        return None

    base_params = {
        "client_id": cid,
        "token": token,
        "openid": openid,
    }
    session = get_api_session()

    try:
        # 各组请求互不依赖, 并发发出(串行的话 11 个请求要一个等一个)
        user_info, resonance_data, map_data = await asyncio.gather(
            _fetch_user_info(session, base_params),
            _fetch_resonance(token, openid, cid),
            _fetch_map_data(session, base_params),
        )
        explore_res_max, resource_map = await asyncio.gather(
            fetch_explore_res_max(),
            _fetch_resource_map(token, openid, cid, map_data),
        )

        # 共鸣接口整体失败: 拿空数据落库会把衣橱/手账刷成一片空白, 按失败处理
        if resonance_data is None:
            raise JournalFetchError("共鸣数据接口异常，请稍后重试")

        # 构建 journal_data 结构
        state = {
            "userData": {},
            "userSelfData": {},
            # 探索总览(exploreResMax 分母 + resourceMap), 渲染层动态取分母
            "exploreOverview": {
                "resMax": explore_res_max or {},
                "resourceMap": resource_map,
            },
        }

        # 验证用户信息是否有效
        if not user_info or not isinstance(user_info, dict):
            logger.error("用户信息为空或格式错误，无法继续处理")
            return None

        role = user_info.get("role", {})
        if not role:
            logger.error("用户信息中缺少role字段")
            return None

        state["userData"]["role_id"] = role.get("uid")
        state["userData"]["nickname"] = role.get("nickname", "未知")
        state["userData"]["level"] = role.get("level", 0)
        state["userData"]["avatar"] = role.get("avatar", "")

        # 从 note/book/info 的 info_from_gm 提取完整用户统计(45 字段)
        # info_from_gm 的 whimsystar_num/dew_num/pillar_num 等已经是心愿原野的真实值
        # (文档 DATA_FIELDS.md 第 2.5 节验证: dew_num=1926 是心愿原野, 不是全局 4020)
        # currency_count[item_id=7/8] 是心愿原野的露珠/星,[24/25] 是伊赞之土的
        resonance_stats = resonance_data.get("userSelfStats", {})
        for key, value in resonance_stats.items():
            state["userData"][key] = value

        # 注意:不再用 map_data 列表长度覆盖 userData 的探索字段
        # map_data 的 pillar/star/dewdrop 是全局所有区域的合计(含多版本累计),
        # 而 userData 的值是心愿原野专属的, 覆盖会导致数据错误(如露珠 1926→4020)。
        # map_data 仅用于"其它收集"区域的 box/read/cruise 统计(在 render 层单独处理)。

        # 落库只留渲染真正读的键: suitCardListData / magicBall* / userSelfStats 下面都
        # 单独存了一份, 整个 resonance_data 再塞一遍只会让缓存体积翻倍
        state["reasonaceCardData"] = {
            key: resonance_data[key] for key in _RESONANCE_CACHE_KEYS if key in resonance_data
        }
        state["suitCardListData"] = resonance_data.get("suitCardListData", resonance_data.get("list", []))
        # 祝福闪光: 配置三层数据 + 用户持有列表(state 层直达, 供渲染器使用)
        state["magicBallData"] = resonance_data.get("magicBallData", {})
        state["magicBallList"] = resonance_data.get("magicBallList", [])

        journal_data = {"state": state}

        # access token 只存 nikiuser.cookie; 缓存里再放一份明文没有任何读取方, 徒增泄露面
        login_info = {
            "user_info": user_info,
            "openid": openid,
        }

        return {
            "login_info": login_info,
            "journal_data": journal_data,
            "map_data": map_data,
        }

    except JournalFetchError:
        raise
    except Exception as e:
        logger.error(f"使用 token 获取数据失败: {e}")
        return None
