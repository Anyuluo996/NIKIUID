"""探索统计服务: 全部地图 × 道具的收集进度。

口径(2026-11-29 与大地图侧栏 20/20 逐项复算一致, 见 D:\\app\\niki\\docs\\MAP_POINTS_API.md):
- 额度 = 大地图点位数: spawner/list + 室内关卡 stage/spawner/list 合并后按分区计数
- 已收集 = map/user/info 列表匹配点位 id: 探索类(星/露珠/柱/画轴/气球/结晶/
  气泡/凝珠/玉琚/玉魄/华灯/金铃)用 star ∪ dewdrop ∪ pillar 并集,
  宝箱(13/14/15/16/259)用 box, 阅读物(20)用 read, 世界巡游(109)用 cruise
- 西西亚不在大地图: 总进度分子走手账缓存的 currency_total_45/44(奇想星/露珠),
  分母走 exploreResMax 的 xixiya_whimsystar_max + xixiya_dew_max
"""

from __future__ import annotations

import json
import time
import asyncio
from typing import Any
from collections import defaultdict

import aiohttp

from gsuid_core.logger import logger

from ..utils import get_api_session
from ..constants import CLIENT_ID, MYL_API_BASE
from ..auth.passport import myl_sign_params
from .explore_service import fetch_explore_res_max
from .draw_num_service import decompress_snappy_payload

# 探索类道具, 匹配 star ∪ dewdrop ∪ pillar 并集(列表名和 catalog 不对应, 不能按名拆)
UNION_CATALOGS: dict[int, str] = {
    11: "奇想星",
    12: "灵感露珠",
    10: "流转之柱",
    169: "奇境画轴",
    132: "奇想气球",
    133: "焰光结晶",
    145: "奇想气泡",
    146: "无忧凝珠",
    167: "奇想玉琚",
    168: "丹青玉魄",
    244: "奇想华灯",
    245: "万相金铃",
}
BOX_CATALOGS: dict[int, str] = {
    13: "初级宝箱",
    14: "中级宝箱",
    15: "高级宝箱",
    16: "散件宝箱",
    259: "大喵宝箱",
}
READ_CATALOGS: dict[int, str] = {20: "阅读物"}
CRUISE_CATALOGS: dict[int, str] = {109: "世界巡游"}

CATALOG_NAMES: dict[int, str] = {
    **UNION_CATALOGS,
    **BOX_CATALOGS,
    **READ_CATALOGS,
    **CRUISE_CATALOGS,
}
CATALOG_STR_IDS = {str(cid) for cid in CATALOG_NAMES}

# 官方道具图标(map/catalog/list 的 icon 字段, 2026-11-29 抓取)
CATALOG_ICONS: dict[int, str] = {
    10: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/ckdDsOtPfQXnGPj9.png",
    11: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/g2MVHEigvPz1kZSt.png",
    12: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/hWcTg3cwpdNecoHc.png",
    13: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/IUpxSXJ3FIqoLPCy.png",
    14: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/0ZFh88sJZ9EmFLOa.png",
    15: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/eDsWFXqm00OcIZvy.png",
    16: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/1mwHICtmxnlDVaMb.png",
    20: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/wEEvjBWsrfB38m4Z.png",
    109: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/EzoioGtm0TN1V9Ua.png",
    132: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/zPsxDQVsVWdRVSIP.png",
    133: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/OFvJh8cYqnL5XwPy.png",
    145: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/n1fCJRFsWkCcxh61.png",
    146: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/sR1K0eo46u3yU0GG.png",
    167: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/M71TlI9ePGu5soGN.png",
    168: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/6SQ2Yj1Bx6Imhzpy.png",
    169: "https://webstatic.papegames.com/5af052bffce5c899/images/bg/pOr3IITuA4SJlF1s.png",
    244: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/XQnVYFmtdLxBjZBZ.png",
    245: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/iUPJPntbuKGbrBu3.png",
    259: "https://webstatic.papegames.com/a6f47b49876cbaff/images/bg/LuMzSQSatikiQpbw.png",
}

# 参与统计的 world_id(12000001 壳顶并入蜗牛城)
WORLD_IDS = ("1", "1010202", "4020034", "10000001", "10000002", "10000010", "10000027", "12000001")

# world_id → 分区显示名(world 1 除外, 它按 dir_config tags 拆两个分区)
WORLD_REGIONS = {
    "1010202": "蜗牛城",
    "12000001": "蜗牛城",
    "4020034": "万相境",
    "10000001": "花焰群岛",
    "10000002": "无忧岛",
    "10000010": "丹青屿",
    "10000027": "丹青之境",
}

# world 1 的 dir_config id → 分区名
WORLD1_PARTITIONS = {1: "心愿原野", 2: "伊赞之土"}

# 分区展示顺序与道具顺序(没有点位数的道具自动跳过)
REGION_PLAN: list[tuple[str, list[int]]] = [
    ("心愿原野", [11, 12, 10, 13, 14, 15, 16, 20, 109]),
    ("伊赞之土", [11, 12, 10, 13, 15, 16, 259, 20, 109]),
    ("蜗牛城", [11, 12, 10, 13, 15, 16, 20, 109]),
    ("万相境", [244, 245, 10, 13, 16, 20]),
    ("花焰群岛", [132, 133, 10, 13, 14, 15, 20]),
    ("无忧岛", [145, 146, 10, 13, 14, 15, 20]),
    ("丹青屿", [167, 168, 169, 10, 13, 14, 15, 20]),
    ("丹青之境", [167, 168, 169, 13, 14, 15, 20]),
]

# 静态点位缓存(进程内, 全用户共享)
_CACHE_TTL = 6 * 3600.0
_static_cache: tuple[dict, float] | None = None


def reset_cache() -> None:
    """清空静态点位缓存(测试钩子)。"""
    global _static_cache
    _static_cache = None


def _loads_deep(value: Any) -> Any:
    """world config 的 i18n/tags 字段多重 JSON 编码, 解到不再是字符串为止。"""
    for _ in range(3):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except ValueError:
            break
    return value


def _parse_dir_config(data: dict) -> dict[str, set[str]]:
    """world/config/list → {分区名: tag 集合}, 只取 world 1 的两个分区。"""
    out: dict[str, set[str]] = {}
    for entry in (data or {}).get("dir_config") or []:
        world = entry.get("world_id", entry.get("world"))
        if str(world or "") != "1":
            continue
        name = WORLD1_PARTITIONS.get(int(entry.get("id") or 0))
        if not name:
            continue
        tags = _loads_deep(entry.get("tags"))
        if isinstance(tags, str):
            tags = [t for t in tags.split(",") if t.strip()]
        if isinstance(tags, list):
            out[name] = {str(t).strip() for t in tags if str(t).strip()}
    return out


def _entry_region(world: str, entry: dict, partitions: dict[str, set[str]]) -> str | None:
    """刷点 → 分区名; world 1 按分区 tags 归属, 归不进的丢弃。"""
    if world == "1":
        tag = str(entry.get("tag") or "")
        for name, tags in partitions.items():
            if tag and tag in tags:
                return name
        return None
    return WORLD_REGIONS.get(world)


def _collect_stage_templates(entries: list[dict]) -> dict[str, dict]:
    """全量刷点里取 {stage_id: 模板字段}。

    官方算法的模板是全量 spawner/list 中第一个 stage_id 匹配的条目,
    它的 catalog 可能不在统计清单里, 所以必须从裁剪前的全量收集。
    """
    out: dict[str, dict] = {}
    for entry in entries:
        stage_id = entry.get("stage_id")
        if stage_id and str(stage_id) not in out:
            out[str(stage_id)] = {"tag": entry.get("tag")}
    return out


def _match_set_for(catalog_id: int, match_sets: dict[str, set]) -> set | None:
    if catalog_id in UNION_CATALOGS:
        return match_sets["union"]
    if catalog_id in BOX_CATALOGS:
        return match_sets["box"]
    if catalog_id in READ_CATALOGS:
        return match_sets["read"]
    if catalog_id in CRUISE_CATALOGS:
        return match_sets["cruise"]
    return None


def build_explore_stats(
    static: dict,
    user_info: dict,
    xixiya: dict | None = None,
    res_max: dict | None = None,
) -> dict:
    """静态点位 + 已收集列表 → {regions: [...], xixiya: {...}|None}(纯函数)。

    Args:
        static: get_static_points() 的返回 {stages, partitions, spawners}
        user_info: map/user/info 的 data(含 star/dewdrop/pillar/box/read/cruise)
        xixiya: {"star": 西西亚奇想星数, "dew": 露珠数}(手账缓存 currency_total_45/44)
        res_max: exploreResMax 字典(西西亚分母)
    """
    match_sets: dict[str, set] = {
        "union": set(),
        "box": set(user_info.get("box") or []),
        "read": set(user_info.get("read") or []),
        "cruise": set(user_info.get("cruise") or []),
    }
    for key in ("star", "dewdrop", "pillar"):
        match_sets["union"].update(user_info.get(key) or [])

    # {(分区, catalog_id): [已收集, 总数]}
    counts: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0])
    stages = static.get("stages") or {}
    stage_tags = static.get("stage_tags") or {}
    partitions = static.get("partitions") or {}

    for world, raw_entries in (static.get("spawners") or {}).items():
        entries = list(raw_entries)
        # 室内关卡标记继承模板刷点的分区(tag), 与大地图侧栏同一算法;
        # 模板取自本世界全量刷点(stage_tags[world]), 不受统计清单裁剪影响
        stage_tags_w = stage_tags.get(world) or {}
        for stage_id, markers in stages.items():
            template = stage_tags_w.get(str(stage_id))
            if template is None:
                continue
            for marker in markers or []:
                if str(marker.get("catalog")) in CATALOG_STR_IDS:
                    entries.append(
                        {
                            "id": marker.get("id"),
                            "catalog": marker.get("catalog"),
                            "tag": template.get("tag"),
                            "stage_id": "",
                        }
                    )
        for entry in entries:
            catalog_id = int(entry.get("catalog") or 0)
            if catalog_id not in CATALOG_NAMES:
                continue
            region = _entry_region(world, entry, partitions)
            if region is None:
                continue
            slot = counts[(region, catalog_id)]
            slot[1] += 1
            ids = _match_set_for(catalog_id, match_sets)
            if ids and entry.get("id") in ids:
                slot[0] += 1

    regions_out = []
    for name, catalog_ids in REGION_PLAN:
        items = []
        for catalog_id in catalog_ids:
            got = counts.get((name, catalog_id))
            if not got or got[1] <= 0:
                continue
            items.append(
                {
                    "catalog": catalog_id,
                    "name": CATALOG_NAMES[catalog_id],
                    "collected": got[0],
                    "total": got[1],
                }
            )
        if not items:
            continue
        regions_out.append(
            {
                "name": name,
                "collected": sum(i["collected"] for i in items),
                "total": sum(i["total"] for i in items),
                "items": items,
            }
        )

    xx = None
    if xixiya:
        res = res_max or {}
        items = []
        for key, catalog_id, max_key in (
            ("star", 11, "xixiya_whimsystar_max"),
            ("dew", 12, "xixiya_dew_max"),
        ):
            total = int(res.get(max_key) or 0)
            if total <= 0:
                continue
            items.append(
                {
                    "catalog": catalog_id,
                    "name": CATALOG_NAMES[catalog_id],
                    "collected": int(xixiya.get(key) or 0),
                    "total": total,
                }
            )
        if items:
            xx = {
                "name": "西西亚",
                "collected": sum(i["collected"] for i in items),
                "total": sum(i["total"] for i in items),
                "items": items,
            }

    return {"regions": regions_out, "xixiya": xx}


async def _fetch_static_points(cid: int) -> dict | None:
    """拉点位四件套(全部免登录), 只保留统计相关 catalog 的字段。"""
    try:
        session = get_api_session()
        timeout = aiohttp.ClientTimeout(total=60)

        async def _stage() -> dict:
            data = myl_sign_params({"client_id": cid})
            async with session.post(
                f"{MYL_API_BASE}/v1/strategy/map/stage/spawner/list",
                json=data,
                timeout=timeout,
            ) as resp:
                # 非 200 必须抛错让整体失败回退旧缓存, 静默吞掉会让残缺数据污染 6h 缓存
                if resp.status != 200:
                    raise RuntimeError(f"stage/spawner/list HTTP {resp.status}")
                raw = await resp.read()
                return json.loads(decompress_snappy_payload(raw).decode("utf-8")).get("stages") or {}

        async def _partitions() -> dict[str, set[str]]:
            data = myl_sign_params({"client_id": cid})
            async with session.post(
                f"{MYL_API_BASE}/v1/strategy/map/world/config/list",
                json=data,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"world/config/list HTTP {resp.status}")
                return _parse_dir_config((await resp.json(content_type=None)).get("data") or {})

        async def _world(world: str) -> tuple[str, list[dict], dict[str, dict]]:
            # catalog_type_id 服务端是坏的, 必须传 [] 拿全量后客户端过滤
            data = myl_sign_params({"client_id": cid, "world_id": world, "catalog_type_id": []})
            async with session.post(
                f"{MYL_API_BASE}/v1/strategy/map/spawner/list",
                json=data,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"spawner/list({world}) HTTP {resp.status}")
                raw = await resp.read()
                entries = json.loads(decompress_snappy_payload(raw).decode("utf-8")).get("list") or []
                trimmed = []
                for e in entries:
                    if str(e.get("catalog")) in CATALOG_STR_IDS:
                        trimmed.append(
                            {
                                "id": e.get("id"),
                                "catalog": e.get("catalog"),
                                "tag": e.get("tag"),
                                "stage_id": e.get("stage_id"),
                            }
                        )
                return world, trimmed, _collect_stage_templates(entries)

        stage, partitions, *world_results = await asyncio.gather(
            _stage(), _partitions(), *(_world(w) for w in WORLD_IDS)
        )
        spawners = {}
        stage_tags: dict[str, dict[str, dict]] = {}
        for world, trimmed, partial_tags in world_results:
            spawners[world] = trimmed
            stage_tags[world] = partial_tags
        if not spawners.get("1"):
            logger.warning("[explore_stats] world1 点位为空, 视为拉取失败")
            return None
        if not partitions:
            logger.warning("[explore_stats] dir_config 分区缺失, world1 无法分区, 视为拉取失败")
            return None
        if not stage:
            logger.warning("[explore_stats] stage/spawner/list 为空, 室内点位缺失, 视为拉取失败")
            return None
        logger.info("[explore_stats] 静态点位就绪: " + ", ".join(f"{w}={len(v)}" for w, v in spawners.items()))
        return {"stages": stage, "stage_tags": stage_tags, "partitions": partitions, "spawners": spawners}
    except Exception as e:
        logger.warning(f"[explore_stats] 静态点位拉取失败: {e}")
        return None


async def get_static_points(client_id: int | None = None) -> dict | None:
    """静态点位(全局共享, TTL 缓存; 拉取失败回退旧缓存)。"""
    global _static_cache
    if _static_cache and time.monotonic() - _static_cache[1] < _CACHE_TTL:
        return _static_cache[0]
    payload = await _fetch_static_points(client_id or CLIENT_ID)
    if payload is not None:
        _static_cache = (payload, time.monotonic())
        return payload
    if _static_cache:
        return _static_cache[0]
    return None


async def _fetch_user_info(token: str, openid: str, cid: int) -> dict | None:
    """map/user/info(需登录); token 失效返回明文 1801, 一律视为失败。"""
    try:
        data = myl_sign_params({"client_id": cid, "token": token, "openid": openid})
        async with get_api_session().post(
            f"{MYL_API_BASE}/v1/strategy/map/user/info",
            json=data,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json(content_type=None)
        if payload.get("code") != 0:
            logger.warning(f"[explore_stats] map/user/info code={payload.get('code')}")
            return None
        return payload.get("data") or {}
    except Exception as e:
        logger.warning(f"[explore_stats] map/user/info 失败: {e}")
        return None


async def get_explore_stats(
    token: str,
    openid: str,
    client_id: int | None = None,
    map_user_info: dict | None = None,
    xixiya: dict | None = None,
) -> dict | None:
    """拉取并聚合探索统计; 任何必需数据失败返回 None。

    Args:
        token/openid/client_id: 用户登录态(map/user/info 用)
        map_user_info: 已拉取的 map/user/info data, 传入可省一次请求
        xixiya: {"star": n, "dew": n}(手账缓存 currency_total_45/44), 缺省不展示西西亚行
    """
    cid = client_id or CLIENT_ID
    static = await get_static_points(cid)
    if static is None:
        return None
    info = map_user_info
    if info is None:
        info = await _fetch_user_info(token, openid, cid)
    if not info:
        return None
    res_max = await fetch_explore_res_max() if xixiya else None
    return build_explore_stats(static, info, xixiya=xixiya, res_max=res_max)


def _pct(collected: int, total: int) -> int:
    if total <= 0:
        return 0
    return round(collected / total * 100)


def format_explore_stats_text(stats: dict) -> str:
    """探索统计 → 文案(渲染失败时的回退, 也是 AI 摘要)。"""
    lines = ["探索统计"]
    for region in stats.get("regions") or []:
        lines.append(f"{region['name']} {_pct(region['collected'], region['total'])}%")
        items = [f"{i['name']} {i['collected']}/{i['total']}" for i in region["items"]]
        for start in range(0, len(items), 3):
            lines.append(" · ".join(items[start : start + 3]))
    xx = stats.get("xixiya")
    if xx:
        parts = [f"{i['name']} {i['collected']}/{i['total']}" for i in xx["items"]]
        lines.append(f"西西亚 {' · '.join(parts)}")
    return "\n".join(lines)
