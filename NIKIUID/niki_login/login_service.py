"""登录会话管理。

流程(参考 NTEUID login_service.py):
1. 用户发「niki登录」→ request_login 生成 auth token,写入 LOGIN_CACHE,
   发登录链接给用户,然后后台 _wait 轮询 cache 等终态
2. 用户在网页填手机号 → POST /niki/sendSmsCode → send_login_sms 调 passport
3. 用户填验证码 → POST /niki/login → perform_login 调 passport.sms_login,
   成功后写 LOGIN_CACHE,触发后台落库 + 刷新数据
4. 后台 _wait 收到终态 → login_done 通知用户结果
"""

from __future__ import annotations

import time
import asyncio
import secrets
from typing import Any
from dataclasses import field, dataclass

from gsuid_core.bot import Bot
from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment

from .transport import NikiCredential as ExternalCredential, TransportError, build_transport
from ..utils.msgs import LoginMsg, send_niki_notify
from ..utils.cache import TimedCache
from ..utils.database import NikiUser, NikiCredential
from ..utils.auth.crypto import generate_device_id
from ..utils.auth.passport import sms_login, send_sms_code, passport_login
from ..niki_config.niki_config import NikiConfig
from ..utils.auth.credential_store import mask_account
from ..utils.services.refresh_service import refresh_user_data

# cache 容量上限;实际等待时长由 NikiLoginTTL 决定
_MAX_LOGIN_TTL_S = 3600
LOGIN_CACHE: TimedCache = TimedCache(timeout=_MAX_LOGIN_TTL_S, maxsize=256)
LOGIN_POLL_INTERVAL = 2.0

# 外置模式下按聊天用户记录进行中的 listen(bot_id:user_id → True)。
# 外置 auth token 是每次随机生成的,不能拿它当防重 key —— 必须按用户维度守卫,
# 否则重复发「niki登录」会为同一用户叠多个会话和监听。
# maxsize 按并发登录人数上限取 1024:LRU 挤掉进行中条目会让守卫失效
EXTERNAL_PENDING: TimedCache = TimedCache(timeout=_MAX_LOGIN_TTL_S, maxsize=1024)
# 用户 → 进行中的外置 auth token:重复请求复用同一会话(服务端按 auth 去重),只重发链接
EXTERNAL_AUTH: TimedCache = TimedCache(timeout=_MAX_LOGIN_TTL_S, maxsize=1024)


def _external_user_key(ev: Event) -> str:
    return f"{ev.bot_id}:{ev.user_id}"


# 后台刷新任务强引用集,防止 task 被 GC
_BACKGROUND_REFRESH_TASKS: set[asyncio.Task] = set()

# 网页登录接口的防滥用限制。任何人发「nk登录」都能拿到一个合法会话 token,
# 所以接口本身必须有频控 —— 否则机器人所在 IP 会被拿去刷短信 / 撞密码和验证码,
# 轻则被游戏方封 IP(所有人都登不了), 重则把别人账号试到锁定
_SMS_MIN_INTERVAL_S = 60.0  # 同一会话两次发短信的最小间隔(与页面按钮冷却一致)
_SMS_MAX_PER_SESSION = 5  # 同一会话最多发几条短信
_SMS_MAX_PER_USER_HOUR = 10  # 同一聊天用户每小时最多几条(换会话也绕不过)
_LOGIN_MAX_FAIL_PER_SESSION = 5  # 同一会话最多失败几次(验证码 / 密码)
_LOGIN_MAX_FAIL_PER_USER_HOUR = 20  # 同一聊天用户每小时最多失败几次
_QUOTA_WINDOW_S = 3600.0
_QUOTA_TRACK_MAX_USERS = 4096  # 计数表上限, 超了先清掉已全部过期的用户

# {user_id: [时间戳(monotonic), ...]}, 只记录最近一小时。
# 验证码与密码分开计: 自动登录存的密码过期时只会耗密码配额, 不影响用户改走短信登录
_sms_marks: dict[str, list[float]] = {}  # 发短信
_sms_fail_marks: dict[str, list[float]] = {}  # 验证码登录失败
_pwd_fail_marks: dict[str, list[float]] = {}  # 账号密码登录失败(网页 / 私聊直登 / 自动登录)


def _recent(marks: dict[str, list[float]], user_id: str) -> list[float]:
    now = time.monotonic()
    recent = [t for t in marks.get(user_id, []) if now - t < _QUOTA_WINDOW_S]
    if recent:
        marks[user_id] = recent
    else:
        marks.pop(user_id, None)
    return recent


def _take_quota(marks: dict[str, list[float]], user_id: str, limit: int) -> bool:
    """占用一个名额: 最近一小时已用满返回 False, 否则记一笔返回 True。"""
    recent = _recent(marks, user_id)
    if len(recent) >= limit:
        return False
    recent.append(time.monotonic())
    marks[user_id] = recent
    if len(marks) > _QUOTA_TRACK_MAX_USERS:
        for key in [k for k in list(marks) if not _recent(marks, k)]:
            marks.pop(key, None)
    return True


def _clear_login_quota() -> None:
    """测试用: 清空频控计数。"""
    _sms_marks.clear()
    _sms_fail_marks.clear()
    _pwd_fail_marks.clear()


def _sms_block_reason(state: LoginState, mobile: str) -> str:
    """发短信前的频控, 返回拦截原因(空串 = 放行, 放行即占用用户配额)。"""
    now = time.monotonic()
    if state.sms_mobile and state.sms_mobile != mobile:
        return "一个登录会话只能验证一个手机号，请重新发送登录指令获取新链接"
    if state.sms_last_at is not None and now - state.sms_last_at < _SMS_MIN_INTERVAL_S:
        wait = int(_SMS_MIN_INTERVAL_S - (now - state.sms_last_at)) + 1
        return f"发送过于频繁，请 {wait} 秒后再试"
    if state.sms_count >= _SMS_MAX_PER_SESSION:
        return "本会话短信发送次数已达上限，请重新发送登录指令获取新链接"
    if not _take_quota(_sms_marks, state.user_id, _SMS_MAX_PER_USER_HOUR):
        return "短信发送过于频繁，请稍后再试"
    return ""


def _login_block_reason(state: LoginState, mobile: str = "") -> str:
    """提交登录前的频控(验证码 / 密码共用前两条), 返回拦截原因(空串 = 放行)。"""
    if mobile and state.sms_mobile and mobile != state.sms_mobile:
        return "手机号与本会话接收验证码的号码不一致"
    if state.fail_count >= _LOGIN_MAX_FAIL_PER_SESSION:
        return "尝试次数过多，请重新发送登录指令获取新链接"
    marks = _sms_fail_marks if mobile else _pwd_fail_marks
    if len(_recent(marks, state.user_id)) >= _LOGIN_MAX_FAIL_PER_USER_HOUR:
        return "尝试次数过于频繁，请稍后再试"
    return ""


def _record_login_fail(state: LoginState, mobile: str = "") -> None:
    """记一次登录失败: 会话内计数 + 用户级小时配额。"""
    state.fail_count += 1
    _take_quota(_sms_fail_marks if mobile else _pwd_fail_marks, state.user_id, _LOGIN_MAX_FAIL_PER_USER_HOUR)


@dataclass
class LoginState:
    """单次登录会话的状态。"""

    user_id: str
    bot_id: str
    group_id: str | None
    device_id: str = field(default_factory=generate_device_id)
    status: str = "pending"  # pending | refreshing | success | failed
    ok: bool = False
    msg: str = ""
    result: dict[str, Any] | None = None  # 刷新结果(success 时)
    # 防滥用: 一个会话只服务一个手机号, 记下发短信与登录失败的次数
    sms_mobile: str = ""
    # None = 本会话还没发过。不能用 0.0 当哨兵: monotonic() 是开机以来的秒数,
    # 刚开机的机器上前 60 秒内 now - 0 < 冷却间隔 恒成立, 所有短信都会被误拦
    sms_last_at: float | None = None
    sms_count: int = 0
    fail_count: int = 0


@dataclass(frozen=True)
class LoginResult:
    ok: bool
    msg: str = ""

    @classmethod
    def fail(cls, msg: str) -> "LoginResult":
        return cls(ok=False, msg=msg)

    @classmethod
    def success(cls, msg: str = "") -> "LoginResult":
        return cls(ok=True, msg=msg)


def _auth_token(user_id: str, bot_id: str | None = None) -> str:
    """生成高熵随机 auth token,避免 user_id 可推导导致的会话劫持。

    用 user_id 作为 key 在 LOGIN_CACHE 里查是否已有进行中的会话(复用链接体验),
    但链接本身携带的是不可预测的随机 token,攻击者无法从公开的 user_id 推出。
    """
    # 先查该用户是否已有活跃 token,有就复用(同一用户不重复开 wait),
    # 终态(success/failed)会话不算活跃:复用会让登录页直接 303 到完成页,
    # 用户拿到打不开的链接且 bot 永远不会通知
    for tok, state in LOGIN_CACHE.items():
        if (
            state
            and getattr(state, "user_id", None) == user_id
            and (bot_id is None or getattr(state, "bot_id", None) == bot_id)
            and getattr(state, "status", None) not in {"success", "failed"}
        ):
            return tok
    return secrets.token_urlsafe(16)


async def _login_ttl_s() -> int:
    return int(NikiConfig.get_config("NikiLoginTTL").data)


class LoginUrlUnavailable(Exception):
    """推不出用户能打开的登录页地址: NikiLoginUrl 留空, 且 Core 监听在通配地址上。"""


# Core 监听在这些地址上只说明「所有网卡都收」, 拼不出任何人能打开的链接(Core 默认 0.0.0.0)
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "[::]"})


async def _login_page_url() -> str:
    """推算对外可访问的登录页 URL。

    优先用配置 NikiLoginUrl; 留空则用 Core 的 HOST/PORT: 回环地址(本机调试)和填了具体
    网卡地址的(局域网部署)照原样拼, HOST 是通配地址时抛 LoginUrlUnavailable。
    这里以前会去 event.kurobbs.com / api.ipify.org / httpbin.org 探测公网 IP 再拼
    http://<公网IP>:<端口>: 宿主机真实 IP 被发进聊天, 用户在明文 HTTP 下提交验证码和
    密码, 而且走了反代或隧道的部署根本连不上这个地址。
    """
    url = NikiConfig.get_config("NikiLoginUrl").data.strip()
    if url:
        # 配了尾斜杠会拼出 //niki/i/... (路由 404), 统一去掉
        url = url if url.startswith(("http://", "https://")) else f"https://{url}"
        return url.rstrip("/")

    host = str(core_config.get_config("HOST") or "").strip()
    if host in _WILDCARD_HOSTS:
        raise LoginUrlUnavailable
    if host in {"localhost", "127.0.0.1"}:
        host = "localhost"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 字面量在 URL 里必须带方括号
    return f"http://{host}:{core_config.get_config('PORT')}"


async def _send_login_link(bot: Bot, ev: Event, url: str) -> None:
    """发送登录链接给用户。支持合并转发(避免风控)。"""
    forward = bool(NikiConfig.get_config("NikiLoginForward").data)
    lines = [
        f"[无限暖暖] 您的id为【{ev.user_id}】",
        LoginMsg.LINK_COPY,
        f" {url}",
        LoginMsg.link_ttl(),
    ]
    if forward:
        await bot.send(MessageSegment.node(lines))
    else:
        await bot.send("\n".join(lines), at_sender=bool(ev.group_id))


async def request_login(bot: Bot, ev: Event) -> None:
    """发起登录:有保存的凭证先自动登录,失败再发网页链接。

    网页链接按 NikiLoginTransport 分流:local 走 Core 内嵌路由,
    http_poll/sse/ws 走外置 niki-login 服务(Core 无需公网暴露)。
    """
    cred = await NikiCredential.get_latest_credential(user_id=ev.user_id, bot_id=ev.bot_id)
    if cred is not None:
        mask = cred.account_mask or "已保存账号"
        await bot.send(
            f"[无限暖暖] 检测到已保存的账号({mask}), 正在自动登录...",
            at_sender=bool(ev.group_id),
        )
        ok, text = await auto_login_with_credential(ev, cred)
        if ok:
            await send_niki_notify(bot, ev, text)
            await bot.send(
                "如需更换账号, 请先发送「退出登录」(会同时清除保存的账号密码)",
                at_sender=bool(ev.group_id),
            )
            return
        # 自动登录失败(密码改了/服务不可用等):告知原因后回退网页链接
        await send_niki_notify(bot, ev, f"自动登录失败: {text}\n已为你生成网页登录链接")

    transport_name = str(NikiConfig.get_config("NikiLoginTransport").data).strip()
    if transport_name in {"", "local"}:
        await _issue_login_link(bot, ev)
    else:
        await _request_login_external(bot, ev)


async def auto_login_with_credential(ev: Event, cred: NikiCredential) -> tuple[bool, str]:
    """用保存的凭证走账号密码登录 + 刷新,返回 (是否成功, 结果文本)。"""
    try:
        account, password = cred.reveal()
    except Exception:
        # 密文/盐损坏(如程序佐料变更后残留旧行):解密会抛错,走回退而不是崩命令
        logger.warning(f"[niki登录] 凭证解密失败 user_id={ev.user_id}, 忽略并回退链接")
        return False, "保存的凭证已损坏, 请重新登录"
    if not account or not password:
        return False, "保存的凭证已损坏, 请重新登录"
    return await _password_login_flow(user_id=ev.user_id, bot_id=ev.bot_id, account=account, password=password)


async def _issue_login_link(bot: Bot, ev: Event) -> None:
    """原有网页登录流程:发链接 → 后台等终态 → 通知结果。"""
    auth_token = _auth_token(ev.user_id, ev.bot_id)
    try:
        login_url = f"{await _login_page_url()}/niki/i/{auth_token}"
    except LoginUrlUnavailable:
        return await bot.send(f"[无限暖暖] {LoginMsg.login_url_missing()}", at_sender=bool(ev.group_id))
    await _send_login_link(bot, ev, login_url)

    # 已有进行中的登录:复用同一个链接,不另开 wait 循环
    if LOGIN_CACHE.get(auth_token):
        return

    LOGIN_CACHE.set(
        auth_token,
        LoginState(
            user_id=ev.user_id,
            bot_id=ev.bot_id,
            group_id=ev.group_id,
        ),
    )

    result = await _wait(auth_token)
    if result is None:
        return await send_niki_notify(bot, ev, LoginMsg.timeout())
    if not result.ok:
        return await send_niki_notify(bot, ev, result.msg)

    # 刷新结果里带 nickname/level,直接展示;nickname 为空说明刷新失败,
    # 把失败原因(result.message)带给用户
    nickname = (result.result or {}).get("nickname") or "搭配师"
    level = (result.result or {}).get("level") or 0
    extra = (result.result or {}).get("message") or ""
    text = f"{LoginMsg.SUCCESS}\n搭配师: {nickname}\n等级: {level}"
    if extra:
        text += f"\n{extra}"
    await send_niki_notify(bot, ev, text)


def _refresh_outcome_text(refresh_result: dict | None) -> tuple[bool, str]:
    """refresh_user_data 结果 → (是否算登录成功, 展示文本)。外置登录与密码直登共用。

    credential_saved=False = token 没落库 = 账号根本没绑上,必须按登录失败回报。
    """
    if refresh_result and refresh_result.get("success"):
        nickname = refresh_result.get("nickname") or "搭配师"
        level = refresh_result.get("level") or 0
        extra = refresh_result.get("message") or ""
        text = f"{LoginMsg.SUCCESS}\n搭配师: {nickname}\n等级: {level}"
        if extra:
            text += f"\n{extra}"
        return True, text
    if refresh_result is not None and not refresh_result.get("credential_saved", True):
        return False, refresh_result.get("refresh_status", "登录失败，请稍后重试")
    fail_msg = (refresh_result or {}).get("refresh_status", "登录凭证已保存,但数据刷新失败")
    # 刷新失败但凭证本身有效:视为登录成功(与网页侧口径一致)
    return True, fail_msg


async def _request_login_external(bot: Bot, ev: Event) -> None:
    """外置登录:niki-login 服务托管登录页与 passport 验证,本端只订阅终态。

    流程:POST /niki/start 建会话 → 发链接 → listen 终态 →
    拿凭证 {token,openid,...} 走 refresh_user_data 落库+刷新 → 通知结果。
    同一用户重复请求时复用进行中的会话,只重发链接,不叠监听。
    """
    base_url = str(NikiConfig.get_config("NikiLoginUrl").data).strip()
    if not base_url:
        logger.warning("[niki登录] 接入方式为外置但 NikiLoginUrl 未配置")
        return await bot.send(
            f"[无限暖暖] {LoginMsg.login_url_missing()}",
            at_sender=bool(ev.group_id),
        )

    user_key = _external_user_key(ev)
    # 复用该用户进行中的会话 token(服务端 create_session 按 auth 去重);没有才新开
    auth_token = EXTERNAL_AUTH.get(user_key) or secrets.token_urlsafe(16)
    EXTERNAL_AUTH.set(user_key, auth_token)

    try:
        transport = build_transport(base_url)
        page_url = await transport.start(
            auth=auth_token,
            user_id=ev.user_id,
            bot_id=ev.bot_id,
            group_id=ev.group_id,
        )
    except TransportError as err:
        EXTERNAL_AUTH.pop(user_key)
        logger.warning(f"[niki登录] 外置 start 失败 user_id={ev.user_id}: {err}")
        return await send_niki_notify(bot, ev, LoginMsg.USER_CENTER_LOGIN_FAILED)
    except Exception as err:
        # transport 之外的一切意外(配置炸了/依赖缺失):兜底通知,不让用户静默失联
        EXTERNAL_AUTH.pop(user_key)
        logger.exception(f"[niki登录] 外置 start 意外异常 user_id={ev.user_id}: {err!r}")
        return await send_niki_notify(bot, ev, LoginMsg.USER_CENTER_LOGIN_FAILED)

    await _send_login_link(bot, ev, page_url)

    # 已有进行中的 listen:仅重发链接,不另开监听,否则多个 listen 会竞争同一终态
    if EXTERNAL_PENDING.get(user_key):
        return
    EXTERNAL_PENDING.set(user_key, True)
    try:
        result = await transport.listen(auth_token)
    except TransportError as err:
        logger.warning(f"[niki登录] 外置 listen 失败 user_id={ev.user_id}: {err}")
        return await send_niki_notify(bot, ev, LoginMsg.USER_CENTER_LOGIN_FAILED)
    except Exception as err:
        # 最终防线:listen 协程里未被 transport 归类的异常也必须给用户一个交代
        logger.exception(f"[niki登录] 外置 listen 意外异常 user_id={ev.user_id}: {err!r}")
        return await send_niki_notify(bot, ev, LoginMsg.USER_CENTER_LOGIN_FAILED)
    finally:
        EXTERNAL_PENDING.pop(user_key)
        EXTERNAL_AUTH.pop(user_key)

    if result is None or result.status == "expired":
        return await send_niki_notify(bot, ev, LoginMsg.timeout())
    if result.status != "success":
        message = result.msg or LoginMsg.USER_CENTER_LOGIN_FAILED
        return await send_niki_notify(bot, ev, message)

    credential = result.credential
    if credential is None:
        # success 但凭证已被消费(重复请求命中已完成会话):结果早已通知过,不再刷失败
        logger.info(f"[niki登录] 外置会话终态已被消费 user_id={ev.user_id},跳过重复处理")
        return await bot.send(
            "[无限暖暖] 本次登录已完成, 请查看之前的登录结果通知",
            at_sender=bool(ev.group_id),
        )

    await _finish_external_login(bot, ev, credential)


async def _finish_external_login(bot: Bot, ev: Event, credential: ExternalCredential) -> None:
    """外置登录成功:票据直接走 refresh_user_data 落库+刷新,与本地模式同一落库口径。

    与本地模式的差异:凭证是 token 票据而非账号密码,无法保存自动登录凭证
    (外置页面不收集密码,私聊直登仍可保存)。
    """
    token_info = {
        "token": credential.token,
        "openid": credential.openid,
        "client_id": credential.client_id,
        "area_id": credential.area_id,
        "device_id": credential.device_id,
        "platform_user_id": ev.user_id,
    }

    auto_refresh = bool(NikiConfig.get_config("NikiLoginAutoRefresh").data)
    try:
        refresh_result = await refresh_user_data(
            user_id=ev.user_id,
            bot_id=ev.bot_id,
            token_info=token_info,
            auto_refresh=auto_refresh,
        )
    except Exception as e:
        logger.exception(f"[niki登录] 外置登录后刷新异常 user_id={ev.user_id}: {e}")
        refresh_result = None

    # 统一文案口径:落库失败按登录失败回报,凭证有效但刷新失败按登录成功+警告回报
    _, text = _refresh_outcome_text(refresh_result)
    await send_niki_notify(bot, ev, text)


async def _wait(auth_token: str) -> LoginState | None:
    """轮询 LOGIN_CACHE 等终态。

    终态不从缓存移除:完成页 /niki/done 会继续轮询 /niki/status/{auth}
    展示真实结果,条目由 TTL 自然过期;终态条目不会被 _auth_token 复用。
    """
    waited = 0.0
    wait_s = await _login_ttl_s()
    while waited < wait_s:
        state: LoginState | None = LOGIN_CACHE.get(auth_token)
        if not state:
            return None
        if state.status in {"success", "failed"}:
            return state
        await asyncio.sleep(LOGIN_POLL_INTERVAL)
        waited += LOGIN_POLL_INTERVAL
    # 超时:仅回收未进入刷新阶段的会话。refreshing 的留给后台任务写终态,
    # 完成页仍能轮询到真实结果(凭证已保存,只是 bot 侧等超时了)
    state = LOGIN_CACHE.get(auth_token)
    if state and state.status != "refreshing":
        LOGIN_CACHE.pop(auth_token)
    return None


async def send_login_sms(auth_token: str, mobile: str) -> LoginResult:
    """网页侧:发送短信验证码。"""
    state: LoginState | None = LOGIN_CACHE.get(auth_token)
    if not state:
        return LoginResult.fail(LoginMsg.session_expired())

    reason = _sms_block_reason(state, mobile)
    if reason:
        return LoginResult.fail(reason)

    result = await send_sms_code(mobile, device_id=state.device_id)
    # 无论成败都进冷却与计数: 上游失败也不能被拿来无限打接口
    state.sms_last_at = time.monotonic()
    state.sms_count += 1
    if result.get("success"):
        # 本会话此后只认这个手机号; passport 可能回传新的 device_id,更新到 state
        state.sms_mobile = mobile
        new_device = result.get("device_id")
        if new_device:
            state.device_id = new_device
        return LoginResult.success(msg=LoginMsg.SMS_SENT)
    return LoginResult.fail(result.get("message", LoginMsg.SMS_SEND_FAILED))


async def _refresh_login_state(auth_token: str, state: LoginState, token_info: dict[str, Any]) -> None:
    """后台执行登录后的数据刷新,把 LOGIN_CACHE 推到终态。

    独立于 HTTP 请求运行:_wait 轮询到终态后给 bot 用户发通知。
    刷新失败但凭证已保存时仍置 success(与原同步逻辑一致),
    失败文案通过 state.result 带回。
    """
    try:
        auto_refresh = bool(NikiConfig.get_config("NikiLoginAutoRefresh").data)
        refresh_result = await refresh_user_data(
            user_id=state.user_id,
            bot_id=state.bot_id,
            token_info=token_info,
            auto_refresh=auto_refresh,
        )
    except Exception as e:
        logger.exception(f"[niki登录] 刷新数据异常 user_id={state.user_id}: {e}")
        refresh_result = None

    # 会话已过期被 TTL 回收:不再回写,避免留下无人消费的幽灵条目
    # (终态条目不会被 _auth_token 复用,但登录页 /niki/i/{auth} 会 404)
    if not LOGIN_CACHE.get(auth_token):
        return

    if refresh_result and refresh_result.get("success"):
        state.status = "success"
        state.ok = True
        state.msg = LoginMsg.SMS_VERIFIED
        state.result = refresh_result
    elif refresh_result is not None and not refresh_result.get("credential_saved", True):
        # token 没落库 = 账号根本没绑上(旧库 schema 不兼容 / 写超时)。
        # 不能按"登录成功但刷新失败"回报 —— 那正是 wo4 实爆时用户看到的误导文案
        state.status = "failed"
        state.ok = False
        state.msg = refresh_result.get("refresh_status", "登录失败，请稍后重试")
        state.result = None
    else:
        fail_msg = (refresh_result or {}).get("refresh_status", "登录凭证已保存，但数据刷新失败")
        state.status = "success"
        state.ok = True
        state.msg = LoginMsg.SMS_VERIFIED
        state.result = {"nickname": "", "level": 0, "message": fail_msg}
    LOGIN_CACHE.set(auth_token, state)


async def perform_login(auth_token: str, mobile: str, code: str) -> LoginResult:
    """网页侧:短信验证码登录。

    只做 passport 短信验证;数据刷新放到后台任务执行,本接口立即返回,
    前端马上跳转完成页(原实现在请求内同步刷新,套装图片下载动辄数十秒,
    超过网关/浏览器超时后 fetch 中断,页面卡在"验证中"不跳转)。
    bot 侧结果由 request_login 的 _wait 轮询 LOGIN_CACHE 终态后通知。
    """
    state: LoginState | None = LOGIN_CACHE.get(auth_token)
    if not state:
        return LoginResult.fail(LoginMsg.session_expired())
    # 幂等守卫:refreshing(刷新已在后台进行)与 success(终态已落,旧标签页
    # 仍停留在登录表单)都不再重走 sms_login —— 验证码已被消费必然失败,
    # 会把 refreshing/success 改写成 failed,污染完成页轮询到的真实结果。
    # failed 会话允许重试:验证码错了换个新验证码再提交是正常路径
    if state.status == "refreshing" or state.ok:
        return LoginResult.success(msg=state.msg or LoginMsg.SMS_VERIFIED)

    reason = _login_block_reason(state, mobile)
    if reason:
        return LoginResult.fail(reason)

    login_result = await sms_login(mobile, code, device_id=state.device_id)
    if not login_result:
        _record_login_fail(state, mobile)
        state.status = "failed"
        state.ok = False
        state.msg = LoginMsg.SMS_LOGIN_FAILED
        LOGIN_CACHE.set(auth_token, state)
        return LoginResult.fail(LoginMsg.SMS_LOGIN_FAILED)

    # 短信验证通过:进入刷新阶段(后台),立即返回成功让前端跳转
    state.status = "refreshing"
    LOGIN_CACHE.set(auth_token, state)

    # 把 platform_user_id 带进去,refresh_service 会用它做存储 key
    token_info = {
        **login_result,
        "platform_user_id": state.user_id,
        "device_id": state.device_id,
    }

    task = asyncio.create_task(_refresh_login_state(auth_token, state, token_info))
    _BACKGROUND_REFRESH_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_REFRESH_TASKS.discard)

    return LoginResult.success(msg=LoginMsg.SMS_VERIFIED)


async def perform_login_password(auth_token: str, account: str, password: str, remember: bool) -> LoginResult:
    """网页侧:账号密码登录(可选记住凭证)。

    与 perform_login 相同的后台刷新模式:本接口只验证并立刻返回,
    前端跳转完成页,bot 侧结果由 _wait 轮询后通知。
    """
    state: LoginState | None = LOGIN_CACHE.get(auth_token)
    if not state:
        return LoginResult.fail(LoginMsg.session_expired())
    # 幂等守卫:同 perform_login
    if state.status == "refreshing" or state.ok:
        return LoginResult.success(msg=state.msg or LoginMsg.SMS_VERIFIED)

    reason = _login_block_reason(state)
    if reason:
        return LoginResult.fail(reason)

    login_result = await passport_login(account, password)
    if not login_result:
        _record_login_fail(state)
        state.status = "failed"
        state.ok = False
        state.msg = "账号密码登录失败,请检查账号密码是否正确"
        LOGIN_CACHE.set(auth_token, state)
        return LoginResult.fail(state.msg)

    # 记住账号密码:入库(AES-GCM 强加密);失败不影响登录本身
    if remember:
        try:
            await NikiCredential.save_credential(
                user_id=state.user_id,
                bot_id=state.bot_id,
                account=account,
                password=password,
            )
            logger.info(f"[niki登录] 网页侧保存凭证 user_id={state.user_id} account={mask_account(account)}")
        except Exception as e:
            logger.warning(f"[niki登录] 保存凭证失败: {e!r}")

    state.status = "refreshing"
    LOGIN_CACHE.set(auth_token, state)

    token_info = {
        **login_result,
        "platform_user_id": state.user_id,
        "device_id": state.device_id,
    }

    task = asyncio.create_task(_refresh_login_state(auth_token, state, token_info))
    _BACKGROUND_REFRESH_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_REFRESH_TASKS.discard)

    return LoginResult.success(msg="登录成功, 请回到对话查看结果")


async def _password_login_flow(
    *,
    user_id: str,
    bot_id: str,
    account: str,
    password: str,
) -> tuple[bool, str]:
    """账号密码登录 + 数据刷新的共用流程(bot 直登与自动登录共用)。

    返回 (是否成功, 展示文本)。
    """
    # 撞库防护: 与网页侧共用同一份「聊天用户 × 每小时」密码失败配额
    if len(_recent(_pwd_fail_marks, user_id)) >= _LOGIN_MAX_FAIL_PER_USER_HOUR:
        return False, "账号密码登录尝试过于频繁，请稍后再试"

    login_result = await passport_login(account, password)
    if not login_result:
        _take_quota(_pwd_fail_marks, user_id, _LOGIN_MAX_FAIL_PER_USER_HOUR)
        return False, "账号密码登录失败,请检查账号密码是否正确"

    token_info = {
        **login_result,
        "platform_user_id": user_id,
        "device_id": "",
    }

    auto_refresh = bool(NikiConfig.get_config("NikiLoginAutoRefresh").data)

    try:
        refresh_result = await refresh_user_data(
            user_id=user_id,
            bot_id=bot_id,
            token_info=token_info,
            auto_refresh=auto_refresh,
        )
    except Exception as e:
        logger.exception(f"[niki登录] 账号密码登录后刷新异常: {e}")
        refresh_result = None

    # 与外置登录共用同一套结果口径(含 credential_saved=False 按失败回报)
    return _refresh_outcome_text(refresh_result)


async def logout(bot: Bot, ev: Event) -> None:
    """退出登录:删除当前账号,并清除保存的自动登录凭证。"""
    # 先清凭证:即使账号行已不存在,也不能留下会被自动登录的密码
    await NikiCredential.delete_credentials(user_id=ev.user_id, bot_id=ev.bot_id)

    user = await NikiUser.get_active(ev.user_id, ev.bot_id)
    if user is None:
        accounts = await NikiUser.list_accounts(ev.user_id, ev.bot_id)
        if not accounts:
            return await send_niki_notify(bot, ev, LoginMsg.NOT_LOGGED_IN)
        user = accounts[0]

    deleted = await NikiUser.delete_account(ev.user_id, ev.bot_id, user.openid)
    if not deleted:
        return await send_niki_notify(bot, ev, LoginMsg.NOT_LOGGED_IN)
    await send_niki_notify(bot, ev, f"{LoginMsg.LOGOUT_DONE}\n保存的账号密码已一并清除")


async def logout_all(bot: Bot, ev: Event) -> None:
    """全部登出(同时清除保存的凭证)。"""
    await NikiCredential.delete_credentials(user_id=ev.user_id, bot_id=ev.bot_id)
    count = await NikiUser.delete_all(ev.user_id, ev.bot_id)
    if count == 0:
        return await send_niki_notify(bot, ev, LoginMsg.NOT_LOGGED_IN)
    await send_niki_notify(bot, ev, f"{LoginMsg.LOGOUT_ALL_DONE}\n保存的账号密码已一并清除")


async def login_by_password(bot: Bot, ev: Event, account: str, password: str) -> None:
    """账号密码直登(无需网页)。

    流程:passport_login 拿 token → 保存凭证(强加密, 供自动登录)
    → refresh_user_data 刷新数据 → 通知结果。
    """
    await bot.send("[无限暖暖] 正在登录...", at_sender=bool(ev.group_id))

    ok, text = await _password_login_flow(user_id=ev.user_id, bot_id=ev.bot_id, account=account, password=password)
    if not ok:
        return await send_niki_notify(bot, ev, text)

    # 登录有效:保存凭证供 nk登录 自动登录(失败不阻断登录结果)
    saved_note = ""
    try:
        await NikiCredential.save_credential(user_id=ev.user_id, bot_id=ev.bot_id, account=account, password=password)
        saved_note = "\n已加密保存账号密码, 下次发送「登录」将自动登录"
        logger.info(f"[niki登录] 保存凭证 user_id={ev.user_id} account={mask_account(account)}")
    except Exception as e:
        logger.warning(f"[niki登录] 保存凭证失败: {e!r}")

    await send_niki_notify(bot, ev, f"{text}{saved_note}")
