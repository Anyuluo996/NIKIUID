"""共鸣卡池日程服务

数据来源: POST /v1/strategy/main/suit/list —— 全服一致的配置, 不需要登录态
(2026-11-29 实测: 只带 client_id + 签名即返回 code 0), 所以没绑定账号也能查。

每个套装自带所属卡池的起止时间(毫秒时间戳), 按 card_pool_id 聚合就是一个卡池:

    card_pool_id         "83"
    card_pool_name       [{"lang": "zh-cn", "text": "谁将群星归还尘世"}]
    card_time_limit_type "固定时间开启"(限定) / "默认开启"(常驻)
    card_start_timestamp / card_end_timestamp   毫秒; 常驻的结束时间是 9999 年哨兵值
    card_start_time / card_end_time             同值的 "%Y-%m-%d %H:%M:%S" 字符串(兜底用)

注意: 接口只保留每个套装「最近一期」的窗口, 复刻会用新的 card_pool_id 覆盖旧窗口,
且没有任何复刻标记(extra 恒为 "{}") —— 所以这里只按时间分「进行中 / 即将开启 /
已结束 / 常驻」, 不判断某个卡池是不是复刻。
"""

from __future__ import annotations

import json
import time
from typing import Any
from datetime import datetime, timezone, timedelta

import aiohttp

from gsuid_core.logger import logger

from ..utils import get_api_session
from ..constants import CLIENT_ID, MYL_API_BASE
from ..auth.passport import myl_sign_params

SUIT_LIST_URL = f"{MYL_API_BASE}/v1/strategy/main/suit/list"

# 接口时间字符串按北京时间解析, 输出也按北京时间
TZ_SHANGHAI = timezone(timedelta(hours=8))

# 限定卡池的 card_time_limit_type
LIMIT_TYPE_FIXED = "固定时间开启"

# 结束时间 ≥ 这一年就算常驻(接口用 9999-01-01 当哨兵值, 不逐字比年份)
PERMANENT_END_TS = int(datetime(2900, 1, 1, tzinfo=TZ_SHANGHAI).timestamp())

# 进程内缓存: 卡池一天最多变一次, 10 分钟足够; 拉取失败时回退到上一次成功的结果
CACHE_TTL_SECONDS = 600.0

_LEVEL_LABELS = {8: "星冕", 5: "五星", 4: "四星"}


def level_label(level: int) -> str:
    """星级 → 展示文案(星冕池是 8 星)。"""
    value = int(level or 0)
    return _LEVEL_LABELS.get(value, f"{value}星")


def _zh_text(node: Any) -> str:
    """i18n 数组 [{lang, text}] → zh-cn 文本; 双重编码的 JSON 字符串也兼容。"""
    value = node
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get("lang") == "zh-cn":
                return str(item.get("text", ""))
        if value and isinstance(value[0], dict):
            return str(value[0].get("text", ""))
        return ""
    if isinstance(value, dict):
        return str(value.get("text", ""))
    return "" if value is None else str(value)


def _to_ts(ms_value: Any, str_value: Any) -> int | None:
    """毫秒时间戳 → 秒; 缺失时退回解析 "YYYY-mm-dd HH:MM:SS" 字符串(北京时间)。"""
    try:
        ms = int(ms_value or 0)
    except (TypeError, ValueError):
        ms = 0
    if ms > 0:
        return ms // 1000
    if str_value:
        try:
            parsed = datetime.strptime(str(str_value).strip(), "%Y-%m-%d %H:%M:%S")
            return int(parsed.replace(tzinfo=TZ_SHANGHAI).timestamp())
        except (ValueError, OverflowError, OSError):
            return None
    return None


def format_time(ts: int) -> str:
    """秒级时间戳 → "YYYY-mm-dd HH:MM"(北京时间)。"""
    return datetime.fromtimestamp(int(ts), tz=TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M")


def format_date(ts: int) -> str:
    """秒级时间戳 → "YYYY-mm-dd"(北京时间)。"""
    return datetime.fromtimestamp(int(ts), tz=TZ_SHANGHAI).strftime("%Y-%m-%d")


def format_countdown(target_ts: int, now: int) -> str:
    """距 target 的剩余时间 → "37天19小时" / "38天" / "5小时20分" / "12分钟"; 已过返回空串。

    取两级单位, 低位为 0 时省略(不写 "38天0小时")。
    """
    seconds = int(target_ts) - int(now)
    if seconds <= 0:
        return ""
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours:
        return f"{hours}小时{minutes}分" if minutes else f"{hours}小时"
    return f"{minutes}分钟"


def _parse_suit(suit: dict[str, Any]) -> dict[str, Any]:
    try:
        level = int(suit.get("level", 5))
    except (TypeError, ValueError):
        level = 5
    return {
        "suit_id": str(suit.get("suit_id", "") or ""),
        "name": _zh_text(suit.get("name")),
        "level": level,
        "level_label": level_label(level),
        "preview_image": str(suit.get("preview_image") or ""),
    }


def _pool_sort_id(pool_id: str) -> int:
    try:
        return int(pool_id)
    except ValueError:
        return 0


def build_pools(suit_list: list[dict] | None) -> tuple[list[dict[str, Any]], int]:
    """suit/list 的套装列表 → 卡池列表(纯函数, 不看当前时间)。

    Returns:
        (卡池列表, 跳过数)。每个卡池: {pool_id, name, start_ts, end_ts, permanent, suits}
        - suits 按星级降序(星冕 8 → 五星 5 → 四星 4), 再按 suit_id
        - permanent 为 True 时 end_ts 归 0(没有结束时间可言)
        - 限时卡池的结束时间解析不出来就没法排日程, 计入跳过数
    """
    groups: dict[str, list[dict]] = {}
    for suit in suit_list or []:
        if not isinstance(suit, dict):
            continue
        pool_id = str(suit.get("card_pool_id") or "")
        if pool_id:
            groups.setdefault(pool_id, []).append(suit)

    pools: list[dict[str, Any]] = []
    skipped = 0
    for pool_id, suits in groups.items():
        head = suits[0]
        start_ts = _to_ts(head.get("card_start_timestamp"), head.get("card_start_time"))
        end_ts = _to_ts(head.get("card_end_timestamp"), head.get("card_end_time"))
        is_fixed = str(head.get("card_time_limit_type") or "") == LIMIT_TYPE_FIXED

        if end_ts is None:
            if is_fixed:
                skipped += 1
                continue
            permanent = True
        else:
            permanent = end_ts >= PERMANENT_END_TS

        parsed_suits = sorted((_parse_suit(s) for s in suits), key=lambda s: (-s["level"], s["suit_id"]))
        name = _zh_text(head.get("card_pool_name"))
        if not name:
            name = parsed_suits[0]["name"] if parsed_suits else f"卡池 {pool_id}"

        pools.append(
            {
                "pool_id": pool_id,
                "name": name,
                "start_ts": start_ts or 0,
                "end_ts": 0 if permanent else int(end_ts or 0),
                "permanent": permanent,
                "suits": parsed_suits,
            }
        )

    pools.sort(key=lambda p: _pool_sort_id(p["pool_id"]))
    return pools, skipped


def classify_pools(pools: list[dict[str, Any]], now: int) -> dict[str, list[dict[str, Any]]]:
    """按当前时刻给卡池分类(纯函数)。

    Returns:
        - open      进行中, 按结束时间升序(快结束的在前)
        - upcoming  尚未开启, 按开始时间升序
        - ended     已结束, 按结束时间降序(最近结束的在前)
        - permanent 常驻, 保持传入顺序
    """
    timed = [p for p in pools if not p.get("permanent")]
    open_pools = [p for p in timed if p["start_ts"] <= now < p["end_ts"]]
    upcoming = [p for p in timed if now < p["start_ts"]]
    ended = [p for p in timed if now >= p["end_ts"]]

    def _id(pool: dict[str, Any]) -> int:
        return _pool_sort_id(pool["pool_id"])

    open_pools.sort(key=lambda p: (p["end_ts"], _id(p)))
    upcoming.sort(key=lambda p: (p["start_ts"], _id(p)))
    ended.sort(key=lambda p: (-p["end_ts"], _id(p)))
    return {
        "open": open_pools,
        "upcoming": upcoming,
        "ended": ended,
        "permanent": [p for p in pools if p.get("permanent")],
    }


def build_schedule(suit_list: list[dict] | None, now: int) -> dict[str, Any]:
    """suit/list 的套装列表 → 当前时刻的卡池日程(build_pools + classify_pools)。"""
    pools, skipped = build_pools(suit_list)
    schedule = classify_pools(pools, now)
    schedule["skipped"] = skipped
    logger.info(
        f"[卡池] 日程构建: 进行中 {len(schedule['open'])} / 即将开启 {len(schedule['upcoming'])} "
        f"/ 已结束 {len(schedule['ended'])} / 常驻 {len(schedule['permanent'])}"
        + (f" / 无法解析 {skipped}" if skipped else "")
    )
    return schedule


def _suits_text(pool: dict[str, Any]) -> str:
    return " · ".join(f"{s['level_label']} {s['name']}" for s in pool["suits"] if s["name"])


def format_schedule_text(schedule: dict[str, Any], now: int, recent: int = 5) -> str:
    """日程文本(渲染失败时的兜底消息, 也是注入给 AI 的摘要)。"""
    lines: list[str] = []
    open_pools = schedule.get("open") or []
    lines.append("【进行中】")
    if open_pools:
        for pool in open_pools:
            countdown = format_countdown(pool["end_ts"], now)
            lines.append(
                f"◆ {pool['name']}: {_suits_text(pool)}\n"
                f"   {format_time(pool['start_ts'])} ~ {format_time(pool['end_ts'])}"
                + (f" (剩 {countdown})" if countdown else "")
            )
    else:
        lines.append("当前没有开放的限定卡池")

    upcoming = schedule.get("upcoming") or []
    if upcoming:
        lines.append("【即将开启】")
        for pool in upcoming:
            countdown = format_countdown(pool["start_ts"], now)
            lines.append(f"◇ {pool['name']}: {_suits_text(pool)}\n   {format_time(pool['start_ts'])} 开启")

    permanent = schedule.get("permanent") or []
    if permanent:
        lines.append("【常驻】")
        for pool in permanent:
            lines.append(f"○ {pool['name']}: {_suits_text(pool)}")

    ended = schedule.get("ended") or []
    if recent and ended:
        lines.append("【最近结束】")
        for pool in ended[:recent]:
            lines.append(f"· {pool['name']}: {_suits_text(pool)} ({format_date(pool['end_ts'])} 结束)")

    fetched_at = schedule.get("fetched_at") or 0
    if fetched_at:
        lines.append(f"数据更新于 {format_time(fetched_at)}" + (" (可能过期)" if schedule.get("stale") else ""))
    return "\n".join(lines)


def format_history_text(schedule: dict[str, Any], count: int = 10) -> str:
    """往期卡池文本: 最近结束的 count 期(按结束时间倒序)。"""
    ended = schedule.get("ended") or []
    shown = ended[: max(0, count)]
    if not shown:
        return "暂无已结束的卡池记录"
    lines = [f"【最近结束的卡池】共 {len(ended)} 期, 显示最近 {len(shown)} 期"]
    for pool in shown:
        lines.append(
            f"{pool['name']}: {_suits_text(pool)}\n  {format_date(pool['start_ts'])} ~ {format_date(pool['end_ts'])}"
        )
    return "\n".join(lines)


async def _fetch_suit_list() -> list[dict] | None:
    """拉取 suit/list(免登录)。失败返回 None。"""
    params = myl_sign_params({"client_id": CLIENT_ID})
    try:
        async with get_api_session().post(
            SUIT_LIST_URL,
            json=params,
            headers={"referer": "https://myl.nuanpaper.com/"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status != 200:
                logger.warning(f"[卡池] suit/list 返回状态 {resp.status}")
                return None
            raw = await resp.read()
    except aiohttp.ClientError as e:
        logger.warning(f"[卡池] suit/list 网络异常: {e}")
        return None
    except Exception as e:
        logger.exception(f"[卡池] suit/list 请求异常: {e}")
        return None

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        logger.warning(f"[卡池] suit/list 响应解析失败: {e}")
        return None
    code = data.get("code")
    if code not in (0, None):
        logger.warning(f"[卡池] suit/list code={code} info={data.get('info', '')}")
        return None
    payload = data.get("data") or {}
    return payload.get("list") or []


# 进程内缓存的是「全量卡池」, 进行中/已结束按每次调用时的当前时刻重算,
# 这样缓存期内卡池到期也不会继续显示成进行中
_cached: dict[str, Any] | None = None
_cache_monotonic: float = 0.0


def reset_cache() -> None:
    """清空进程内缓存(测试用)。"""
    global _cached, _cache_monotonic
    _cached = None
    _cache_monotonic = 0.0


async def get_pool_schedule(now: int | None = None) -> dict[str, Any] | None:
    """取卡池日程: 缓存未过期直接用缓存, 否则拉取 suit/list。

    拉取失败时回退到上一次成功的结果(stale=True, 调用方可提示"数据可能过期");
    从没成功过才返回 None。
    """
    global _cached, _cache_monotonic
    now = int(time.time()) if now is None else int(now)
    fresh = _cached is not None and time.monotonic() - _cache_monotonic < CACHE_TTL_SECONDS
    if not fresh:
        suit_list = await _fetch_suit_list()
        if suit_list is None:
            if _cached is not None:
                logger.warning("[卡池] suit/list 拉取失败, 使用上次缓存")
                return {**classify_pools(_cached["pools"], now), **_cached, "stale": True}
            return None
        pools, skipped = build_pools(suit_list)
        _cached = {"pools": pools, "skipped": skipped, "fetched_at": int(time.time())}
        _cache_monotonic = time.monotonic()

    schedule = classify_pools(_cached["pools"], now)
    schedule.update(skipped=_cached["skipped"], fetched_at=_cached["fetched_at"], stale=False)
    return schedule
