"""外置登录(niki-login 服务)链路测试。

覆盖:
- transport HMAC 签名与终态解析(status/events/ws 共用的 _StatusModel)
- HttpPollTransport listen 的轮询/超时/网络重试行为(httpx MockTransport 注入)
- request_login 按 NikiLoginTransport 分流
- _request_login_external 全流程: start → 发链接 → listen 终态 → 凭证刷新 → 通知
- 幂等守卫(EXTERNAL_PENDING)、异常与超时路径
"""

from __future__ import annotations

import hmac as hmac_mod
import json
import asyncio
import hashlib

import httpx
import pytest

from gsuid_core.plugins.NIKIUID.NIKIUID.niki_login import transport as transport_mod, login_service
from gsuid_core.plugins.NIKIUID.NIKIUID.niki_login.transport import (
    SseTransport,
    NikiCredential,
    HttpPollTransport,
    _sign,
    _to_result,
    _StatusModel,
    build_transport,
)


class _FakeConfig:
    def __init__(self, data) -> None:
        self.data = data


class FakeBot:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, msg, **kwargs):
        self.sent.append(msg)


class FakeEv:
    def __init__(self, user_id="10001", bot_id="nb2", group_id=None):
        self.user_id = user_id
        self.bot_id = bot_id
        self.group_id = group_id


@pytest.fixture(autouse=True)
def _setup_env(monkeypatch):
    """清空缓存 + stub 配置,隔离模块级状态。"""
    login_service.LOGIN_CACHE.clear()
    login_service.EXTERNAL_PENDING.clear()
    login_service._clear_login_quota()
    monkeypatch.setattr(
        login_service.NikiConfig,
        "get_config",
        lambda k: {
            "NikiLoginTransport": _FakeConfig("http_poll"),
            "NikiLoginUrl": _FakeConfig("https://login.example.com"),
            "NikiLoginSecret": _FakeConfig("test-secret"),
            "NikiLoginTTL": _FakeConfig(30),
            "NikiLoginForward": _FakeConfig(False),
            "NikiLoginAutoRefresh": _FakeConfig(True),
        }[k],
    )
    yield
    login_service.LOGIN_CACHE.clear()
    login_service.EXTERNAL_PENDING.clear()
    for task in list(login_service._BACKGROUND_REFRESH_TASKS):
        task.cancel()


# ---------------------------------------------------------------------------
# transport 层
# ---------------------------------------------------------------------------


class TestSigning:
    def test_sign_matches_hmac_sha256(self):
        expected = hmac_mod.new(b"test-secret", b"start|auth1|u1|123", hashlib.sha256).hexdigest()
        assert _sign(["start", "auth1", "u1", "123"]) == expected

    def test_empty_secret_means_unsigned(self, monkeypatch):
        monkeypatch.setattr(transport_mod, "_secret", lambda: "")
        assert _sign(["listen", "a", "1"]) == ""


class TestStatusModel:
    def test_success_with_credential(self):
        payload = {
            "status": "success",
            "msg": "登录成功",
            "credential": {
                "kind": "niki",
                "token": "t",
                "openid": "o",
                "client_id": 1106,
                "area_id": 1,
                "device_id": "d",
            },
        }
        parsed = _StatusModel.model_validate(payload)
        result = _to_result(parsed)
        assert result is not None
        assert result.status == "success"
        assert isinstance(result.credential, NikiCredential)
        assert result.credential.token == "t"

    def test_non_terminal_states_map_to_none(self):
        for status in ("pending", "heartbeat"):
            assert _to_result(_StatusModel.model_validate({"status": status})) is None

    def test_expired_without_credential(self):
        result = _to_result(_StatusModel.model_validate({"status": "expired"}))
        assert result is not None
        assert result.status == "expired"
        assert result.credential is None

    def test_unknown_kind_rejected(self):
        with pytest.raises(Exception):
            _StatusModel.model_validate({"status": "success", "credential": {"kind": "other", "token": "t"}})


class TestBuildTransport:
    def test_unknown_transport_raises(self, monkeypatch):
        monkeypatch.setattr(transport_mod.NikiConfig, "get_config", lambda _k: _FakeConfig("carrier_pigeon"))
        with pytest.raises(transport_mod.TransportError):
            build_transport("https://x.example.com")

    @pytest.mark.parametrize("name,cls", [("http_poll", HttpPollTransport), ("sse", SseTransport)])
    def test_known_transports(self, monkeypatch, name, cls):
        monkeypatch.setattr(transport_mod.NikiConfig, "get_config", lambda _k: _FakeConfig(name))
        assert isinstance(build_transport("https://x.example.com"), cls)


def _mock_client(monkeypatch, handler) -> None:
    """把 transport 模块用的 httpx.AsyncClient 换成绑定 MockTransport 的工厂(用例结束自动还原)。"""
    # 必须在 patch 前捕获真实类: patch 后 httpx.AsyncClient 就是 factory 自己, 再引用会套娃
    real_cls = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("trust_env", None)
        return real_cls(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(transport_mod.httpx, "AsyncClient", factory)


class TestHttpPollTransport:
    @pytest.mark.asyncio
    async def test_listen_returns_success_once_published(self, monkeypatch):
        state = {"polls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            state["polls"] += 1
            assert request.url.path == "/niki/status/auth-x"
            ts = request.url.params["ts"]
            sig = request.url.params["sig"]
            assert sig == _sign(["listen", "auth-x", ts])
            if state["polls"] < 2:
                return httpx.Response(200, json={"status": "pending"})
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "msg": "登录成功",
                    "credential": {"kind": "niki", "token": "t1", "openid": "o1"},
                },
            )

        monkeypatch.setattr(transport_mod, "POLL_INTERVAL_S", 0.01)
        _mock_client(monkeypatch, handler)
        result = await HttpPollTransport("https://login.example.com").listen("auth-x")
        assert result is not None and result.status == "success"
        assert result.credential.openid == "o1"
        assert state["polls"] == 2

    @pytest.mark.asyncio
    async def test_listen_returns_none_on_ttl_exhaustion(self, monkeypatch):
        def handler(_request):
            return httpx.Response(200, json={"status": "pending"})

        monkeypatch.setattr(transport_mod, "POLL_INTERVAL_S", 0.01)
        monkeypatch.setattr(transport_mod, "_login_ttl_s", lambda: 0.05)
        _mock_client(monkeypatch, handler)
        result = await HttpPollTransport("https://login.example.com").listen("auth-y")
        assert result is None

    @pytest.mark.asyncio
    async def test_listen_retries_network_errors(self, monkeypatch):
        state = {"fails": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if state["fails"] < 2:
                state["fails"] += 1
                raise httpx.ConnectError("boom")
            return httpx.Response(200, json={"status": "expired"})

        monkeypatch.setattr(transport_mod, "POLL_INTERVAL_S", 0.01)
        _mock_client(monkeypatch, handler)
        result = await HttpPollTransport("https://login.example.com").listen("auth-z")
        assert result is not None and result.status == "expired"
        assert state["fails"] == 2

    @pytest.mark.asyncio
    async def test_listen_raises_on_http_error_status(self, monkeypatch):
        def handler(_request):
            return httpx.Response(500, text="boom")

        _mock_client(monkeypatch, handler)
        with pytest.raises(transport_mod.TransportError, match="500"):
            await HttpPollTransport("https://login.example.com").listen("auth-e")

    @pytest.mark.asyncio
    async def test_start_posts_signed_body_and_returns_page_url(self, monkeypatch):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["path"] = request.url.path
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"auth": "auth-s", "expires_in_s": 600})

        _mock_client(monkeypatch, handler)
        url = await HttpPollTransport("login.example.com/").start(
            auth="auth-s", user_id="u1", bot_id="nb2", group_id="g1"
        )
        assert url == "https://login.example.com/niki/i/auth-s"
        assert captured["path"] == "/niki/start"
        body = captured["body"]
        assert body["auth"] == "auth-s"
        assert body["sig"] == _sign(["start", "auth-s", "u1", str(body["ts"])])

    @pytest.mark.asyncio
    async def test_start_transport_error_on_unreachable(self, monkeypatch):
        def handler(_request):
            raise httpx.ConnectError("down")

        _mock_client(monkeypatch, handler)
        with pytest.raises(transport_mod.TransportError, match="网络错误"):
            await HttpPollTransport("https://login.example.com").start(auth="a", user_id="u", bot_id="b", group_id=None)


class TestSseTransport:
    @pytest.mark.asyncio
    async def test_consume_sse_parses_terminal_event(self):
        lines = [
            ": ping",
            "event: status",
            'data: {"status": "pending"}',
            "",
            "event: status",
            'data: {"status": "success", "msg": "ok", "credential": {"kind": "niki", "token": "t", "openid": "o"}}',
            "",
        ]

        class _FakeResponse:
            async def aiter_lines(self):
                for line in lines:
                    yield line

        result = await SseTransport._consume_sse(_FakeResponse())
        assert result is not None
        assert result.status == "success"
        assert result.credential.openid == "o"


# ---------------------------------------------------------------------------
# login_service 外置流程
# ---------------------------------------------------------------------------


class _FakeTransport:
    """可编程 transport 替身。"""

    def __init__(self, result=None, start_error=None, listen_error=None):
        self.result = result
        self.start_error = start_error
        self.listen_error = listen_error
        self.starts: list[dict] = []
        self.listens: list[str] = []

    async def start(self, **kwargs):
        if self.start_error:
            raise self.start_error
        self.starts.append(kwargs)
        return f"https://login.example.com/niki/i/{kwargs['auth']}"

    async def listen(self, auth):
        self.listens.append(auth)
        if self.listen_error:
            raise self.listen_error
        return self.result


def _ok_result(auth="auth-1"):
    return transport_mod.TransportResult(
        status="success",
        msg="登录成功",
        credential=NikiCredential(token="t", openid="o", client_id=1106, area_id=1, device_id="d"),
    )


@pytest.mark.asyncio
async def test_external_flow_success_refreshes_and_notifies(monkeypatch):
    fake = _FakeTransport(result=_ok_result())
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    refresh_calls: list[dict] = []

    async def fake_refresh(**kwargs):
        refresh_calls.append(kwargs)
        return {"success": True, "nickname": "小暖", "level": 60}

    monkeypatch.setattr(login_service, "refresh_user_data", fake_refresh)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)

    assert len(fake.starts) == 1
    assert fake.starts[0]["user_id"] == "10001"
    assert bot.sent, "应发链接与结果通知"
    link = bot.sent[0]
    assert "/niki/i/" in link
    assert "小暖" in bot.sent[-1]
    assert refresh_calls, "凭证应走 refresh_user_data"
    info = refresh_calls[0]["token_info"]
    assert info["token"] == "t" and info["openid"] == "o"
    assert info["device_id"] == "d"
    assert info["platform_user_id"] == "10001"


@pytest.mark.asyncio
async def test_external_flow_missing_url_notifies_config_error(monkeypatch):
    async def _broken(*_a, **_k):
        raise AssertionError("未配置 URL 不应触碰 transport")

    monkeypatch.setattr(login_service, "build_transport", _broken)
    monkeypatch.setattr(
        login_service.NikiConfig,
        "get_config",
        lambda k: _FakeConfig("") if k == "NikiLoginUrl" else _FakeConfig("http_poll"),
    )

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert any("登录" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_external_flow_start_failure(monkeypatch):
    fake = _FakeTransport(start_error=transport_mod.TransportError("start down"))
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    async def no_refresh(**_kwargs):
        raise AssertionError("start 失败不应刷新")

    monkeypatch.setattr(login_service, "refresh_user_data", no_refresh)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert fake.starts == []
    assert any("失败" in s or "异常" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_external_flow_timeout(monkeypatch):
    fake = _FakeTransport(result=None)
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert any("超时" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_external_flow_expired(monkeypatch):
    fake = _FakeTransport(result=transport_mod.TransportResult(status="expired", msg="", credential=None))
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert any("超时" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_external_flow_failed_status_passes_service_msg(monkeypatch):
    fake = _FakeTransport(result=transport_mod.TransportResult(status="failed", msg="服务端失败文案", credential=None))
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert any("服务端失败文案" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_external_flow_refresh_failure_reports_error(monkeypatch):
    """credential_saved=False:token 没落库,按登录失败回报而非『刷新失败』。"""
    fake = _FakeTransport(result=_ok_result())
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    async def bad_refresh(**_kwargs):
        return {"success": False, "credential_saved": False, "refresh_status": "登录凭证保存失败"}

    monkeypatch.setattr(login_service, "refresh_user_data", bad_refresh)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert any("登录凭证保存失败" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_request_login_routes_by_transport(monkeypatch):
    """transport=external 走外置;local 走本地(本地不发 /niki/start)。"""
    called = {"external": 0, "local": 0}

    async def fake_external(_bot, _ev):
        called["external"] += 1

    async def fake_local(_bot, _ev):
        called["local"] += 1

    monkeypatch.setattr(login_service, "_request_login_external", fake_external)
    monkeypatch.setattr(login_service, "_issue_login_link", fake_local)

    async def no_cred(**_kwargs):
        return None

    monkeypatch.setattr(login_service.NikiCredential, "get_latest_credential", no_cred)

    bot, ev = FakeBot(), FakeEv()
    await login_service.request_login(bot, ev)
    assert called == {"external": 1, "local": 0}

    monkeypatch.setattr(login_service.NikiConfig, "get_config", lambda k: _FakeConfig("local"))
    await login_service.request_login(bot, ev)
    assert called["local"] == 1


@pytest.mark.asyncio
async def test_external_flow_reuses_pending_session_and_single_listen(monkeypatch):
    """重复发「niki登录」:复用同一 auth 会话、只重发链接、不叠第二个 listen。

    外置 token 每次随机生成,防重 key 必须按用户维度(EXTERNAL_PENDING/EXTERNAL_AUTH),
    否则守卫形同虚设 —— 这是对照 NTEUID(确定性 token)改造时最易丢的行为。
    """
    fake = _FakeTransport()

    async def blocking_listen(auth):
        # 模拟用户一直没操作:listen 挂起不返回,直到测试取消
        fake.listens.append(auth)
        await asyncio.Event().wait()

    fake.listen = blocking_listen
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)

    bot1, ev1 = FakeBot(), FakeEv(user_id="dup-user")
    task1 = asyncio.create_task(login_service._request_login_external(bot1, ev1))
    await asyncio.sleep(0.01)  # 让第一个请求进入 listen

    items = login_service.EXTERNAL_AUTH.items()
    first_token = items[0][1] if items else None
    assert first_token, "第一个请求应登记进行中的会话 token"

    # 重复请求:重发链接,不开新 listen,不换 token
    bot2 = FakeBot()
    ev2 = FakeEv(user_id="dup-user")
    await login_service._request_login_external(bot2, ev2)
    assert len(fake.listens) == 1, "重复请求不应叠第二个监听"
    assert len(fake.starts) == 2  # start 会打两次(服务端按 auth 去重),但 token 相同
    assert fake.starts[1]["auth"] == first_token
    assert len(bot1.sent) == 1 and len(bot2.sent) == 1  # 各发一次链接

    task1.cancel()
    try:
        await task1
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_external_flow_success_without_credential_notifies_done(monkeypatch):
    """success 但凭据已被消费(重复请求命中已完成会话):提示已完成, 不报失败、不刷新。"""

    async def no_refresh(**_kwargs):
        raise AssertionError("凭据已消费不应再刷新")

    fake = _FakeTransport(result=transport_mod.TransportResult(status="success", msg="登录成功", credential=None))
    monkeypatch.setattr(login_service, "build_transport", lambda _base: fake)
    monkeypatch.setattr(login_service, "refresh_user_data", no_refresh)

    bot, ev = FakeBot(), FakeEv()
    await login_service._request_login_external(bot, ev)
    assert any("已完成" in s for s in bot.sent)
    assert not any("失败" in s for s in bot.sent)


@pytest.mark.asyncio
async def test_poll_garbage_payload_raises_transport_error(monkeypatch):
    """poll 返回非协议数据(反代截断/注入):转 TransportError 而非异常逃逸。"""

    def handler(_request):
        return httpx.Response(200, content=b"<html>gateway error</html>")

    _mock_client(monkeypatch, handler)
    with pytest.raises(transport_mod.TransportError, match="非协议数据"):
        await HttpPollTransport("https://login.example.com").listen("auth-bad")


class TestGachaUrlGuard:
    """外置模式下抽卡页域名:未单独配置 NikiGachaUrl 时报配置指引,不发 404 链接。"""

    @pytest.mark.asyncio
    async def test_external_mode_without_gacha_url_raises(self, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router

        configs = {
            "NikiGachaUrl": "",
            "NikiLoginTransport": "sse",
            "NikiLoginUrl": "https://login.example.com",
        }
        monkeypatch.setattr(page_router.NikiConfig, "get_config", lambda k: _FakeConfig(configs[k]))
        with pytest.raises(page_router.GachaUrlUnavailable):
            await page_router._gacha_page_url()

    @pytest.mark.asyncio
    async def test_external_mode_with_gacha_url_uses_it(self, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router

        configs = {
            "NikiGachaUrl": "core.example.com/",
            "NikiLoginTransport": "sse",
            "NikiLoginUrl": "https://login.example.com",
        }
        monkeypatch.setattr(page_router.NikiConfig, "get_config", lambda k: _FakeConfig(configs[k]))
        assert await page_router._gacha_page_url() == "https://core.example.com"

    @pytest.mark.asyncio
    async def test_local_mode_falls_back_to_login_url(self, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router

        async def fake_login_url():
            return "https://core.example.com"

        monkeypatch.setattr(page_router, "_login_page_url", fake_login_url)
        configs = {"NikiGachaUrl": "", "NikiLoginTransport": "local", "NikiLoginUrl": ""}
        monkeypatch.setattr(page_router.NikiConfig, "get_config", lambda k: _FakeConfig(configs[k]))
        assert await page_router._gacha_page_url() == "https://core.example.com"
