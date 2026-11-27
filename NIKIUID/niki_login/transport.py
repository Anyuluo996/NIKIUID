"""外置登录传输层(与 nte-login 同协议)。

参考 NTEUID/nte_login/transport.py:插件作为客户端,先 POST /niki/start
创建会话,再通过 http_poll / sse / ws 三种方式之一订阅终态。

协议:
- POST {base}/niki/start      body={auth,user_id,bot_id,group_id,ts,sig}
  sig = HMAC-SHA256(secret, "start|auth|user_id|ts")
- GET  {base}/niki/status/{auth}?ts&sig    (http_poll 轮询)
- GET  {base}/niki/events/{auth}?ts&sig    (SSE 流)
- WS   {base}/niki/ws/{auth}?ts&sig       (WebSocket)
  listen 签名 sig = HMAC-SHA256(secret, "listen|auth|ts")

终态事件结构 {status, msg, credential},credential 仅 success 时非空:
{kind: "niki", token, openid, client_id, area_id, device_id}
"""

from __future__ import annotations

import hmac
import json
import time
import asyncio
import hashlib
from typing import Literal, Protocol, Annotated
from dataclasses import dataclass

import httpx
from pydantic import Field, BaseModel, ConfigDict, ValidationError

from gsuid_core.logger import logger

from ..niki_config.niki_config import NikiConfig

START_TIMEOUT_S = 10.0
POLL_INTERVAL_S = 2.0


def _login_ttl_s() -> int:
    return int(NikiConfig.get_config("NikiLoginTTL").data)


def _secret() -> str:
    return str(NikiConfig.get_config("NikiLoginSecret").data).strip()


class TransportError(RuntimeError):
    pass


class _ProtocolModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class NikiCredential(_ProtocolModel):
    kind: Literal["niki"] = "niki"
    token: str = Field(min_length=1, description="passport 登录 token")
    openid: str = Field(min_length=1, description="passport 用户 nid")
    client_id: int = Field(default=1106, description="MYL client_id")
    area_id: int = Field(default=1, description="MYL area_id")
    device_id: str = Field(default="", description="passport 设备 ID,供后续刷新链路复用")


Credential = Annotated[NikiCredential, Field(discriminator="kind")]


class _StatusModel(_ProtocolModel):
    status: Literal["pending", "success", "failed", "expired", "heartbeat"] = Field(description="登录会话状态")
    msg: str = Field(default="", description="给用户看的展示文案")
    credential: Credential | None = Field(default=None, description="终态为 success 时的凭据")


@dataclass(frozen=True, slots=True)
class TransportResult:
    status: Literal["success", "failed", "expired"]
    msg: str
    credential: NikiCredential | None


class LoginTransport(Protocol):
    async def start(
        self,
        *,
        auth: str,
        user_id: str,
        bot_id: str,
        group_id: str | None,
    ) -> str: ...

    async def listen(self, auth: str) -> TransportResult | None: ...


def _sign(parts: list[str]) -> str:
    secret = _secret()
    if not secret:
        return ""
    return hmac.new(secret.encode(), "|".join(parts).encode(), hashlib.sha256).hexdigest()


def _to_result(payload: _StatusModel) -> TransportResult | None:
    match payload.status:
        case "success" | "failed" | "expired":
            return TransportResult(
                status=payload.status,
                msg=payload.msg,
                credential=payload.credential,
            )
        case _:
            return None


def _normalize_base_url(raw: str) -> str:
    raw = raw.strip().rstrip("/")
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    return raw


class _Base:
    def __init__(self, base_url: str):
        self.base_url = _normalize_base_url(base_url)

    async def start(
        self,
        *,
        auth: str,
        user_id: str,
        bot_id: str,
        group_id: str | None,
    ) -> str:
        ts = int(time.time())
        body = {
            "auth": auth,
            "user_id": user_id,
            "bot_id": bot_id,
            "group_id": group_id,
            "ts": ts,
            "sig": _sign(["start", auth, user_id, str(ts)]),
        }
        url = f"{self.base_url}/niki/start"
        logger.debug(f"[NIKI-LOGIN] POST {url} auth={auth[:6]}***")
        try:
            async with httpx.AsyncClient(timeout=START_TIMEOUT_S, trust_env=False) as client:
                resp = await client.post(url, json=body)
        except httpx.HTTPError as err:
            raise TransportError(f"外置登录服务网络错误 url={url}: {err!r}") from err

        if resp.status_code != 200:
            detail = resp.text
            if detail == "":
                detail = "<empty>"
            # 响应体可能回显 payload,截断防日志撑爆
            raise TransportError(f"外置登录服务 start 返回 HTTP {resp.status_code} url={url}: {detail[:200]}")

        return f"{self.base_url}/niki/i/{auth}"


class HttpPollTransport(_Base):
    async def listen(self, auth: str) -> TransportResult | None:
        # 墙钟计账而非 sleep 累加: 服务端黑洞时单次请求挂满 START_TIMEOUT_S,
        # 按睡眠累加会把真实等待拉长到数倍 TTL,用户超时通知严重延迟
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _login_ttl_s()
        async with httpx.AsyncClient(timeout=START_TIMEOUT_S, trust_env=False) as client:
            while loop.time() < deadline:
                ts = int(time.time())
                params = {"ts": ts, "sig": _sign(["listen", auth, str(ts)])}
                try:
                    resp = await client.get(f"{self.base_url}/niki/status/{auth}", params=params)
                except httpx.HTTPError as err:
                    logger.debug(f"[NIKI-LOGIN] poll 网络错误,将重试: {err!r}")
                    await asyncio.sleep(POLL_INTERVAL_S)
                    continue
                if resp.status_code != 200:
                    raise TransportError(f"poll 返回 HTTP {resp.status_code}: {resp.text[:200]}")

                try:
                    payload = _StatusModel.model_validate_json(resp.text)
                except ValidationError as err:
                    raise TransportError(f"poll 返回非协议数据: {err!r}") from err
                terminal = _to_result(payload)
                if terminal is not None:
                    return terminal
                await asyncio.sleep(POLL_INTERVAL_S)
        return None


class SseTransport(_Base):
    async def listen(self, auth: str) -> TransportResult | None:
        wait_s = _login_ttl_s()
        ts = int(time.time())
        params = {"ts": ts, "sig": _sign(["listen", auth, str(ts)])}
        url = f"{self.base_url}/niki/events/{auth}"
        # 服务端心跳会重置 httpx 的 idle timer,所以 httpx.Timeout 不能保证绝对超时;
        # 套一层 asyncio.timeout 做硬截断,跟 ws 行为对齐
        timeout = httpx.Timeout(wait_s, connect=START_TIMEOUT_S)
        try:
            async with asyncio.timeout(wait_s):
                async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                    async with client.stream("GET", url, params=params) as response:
                        if response.status_code != 200:
                            body = await response.aread()
                            raise TransportError(
                                f"SSE 握手失败 HTTP {response.status_code}: {body.decode(errors='ignore')[:200]}"
                            )
                        return await self._consume_sse(response)
        except TimeoutError:
            return None
        except TransportError:
            raise
        except (httpx.HTTPError, json.JSONDecodeError, ValidationError) as err:
            # JSONDecodeError: 流被截断/中间层注入了非协议数据,不能让异常静默逃逸到命令层
            raise TransportError(f"SSE 数据错误: {err!r}") from err

    @staticmethod
    async def _consume_sse(response: httpx.Response) -> TransportResult | None:
        buffer: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith(":"):
                continue  # SSE 注释行(心跳)
            if line == "":
                if not buffer:
                    continue
                raw = "".join(buffer)
                buffer.clear()
                payload = _StatusModel.model_validate(json.loads(raw))
                terminal = _to_result(payload)
                if terminal is not None:
                    return terminal
                continue
            if line.startswith("data:"):
                buffer.append(line[5:].lstrip())
        return None


class WsTransport(_Base):
    async def listen(self, auth: str) -> TransportResult | None:
        try:
            from websockets.exceptions import WebSocketException
            from websockets.asyncio.client import connect
        except ImportError as err:
            raise TransportError("ws 模式需要安装 `websockets` 库") from err

        ts = int(time.time())
        ws_base = self.base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        url = f"{ws_base}/niki/ws/{auth}?ts={ts}&sig={_sign(['listen', auth, str(ts)])}"

        try:
            async with asyncio.timeout(_login_ttl_s()):
                async with connect(url, open_timeout=START_TIMEOUT_S, proxy=None) as ws:
                    async for raw in ws:
                        try:
                            payload = _StatusModel.model_validate_json(raw)
                        except (ValueError, ValidationError) as err:
                            # 心跳/坏帧之外的非法数据:转 TransportError,不让异常逃逸到命令层
                            raise TransportError(f"ws 返回非协议数据: {err!r}") from err
                        terminal = _to_result(payload)
                        if terminal is not None:
                            return terminal
        except TimeoutError:
            return None
        except TransportError:
            raise
        except WebSocketException as err:
            # websockets 14 的握手失败(InvalidStatus)/连接中断(ConnectionClosed)
            # 都继承 WebSocketException 而非 OSError,不捕会让用户静默失联
            raise TransportError(f"ws 连接失败: {err!r}") from err
        except OSError as err:
            raise TransportError(f"ws 连接失败: {err!r}") from err
        return None


_TRANSPORTS: dict[str, type[LoginTransport]] = {
    "http_poll": HttpPollTransport,
    "sse": SseTransport,
    "ws": WsTransport,
}


def build_transport(base_url: str) -> LoginTransport:
    name = str(NikiConfig.get_config("NikiLoginTransport").data).strip()
    factory = _TRANSPORTS.get(name)
    if factory is None:
        raise TransportError(f"未知 transport:{name}(可选:{', '.join(_TRANSPORTS)})")
    return factory(base_url)
