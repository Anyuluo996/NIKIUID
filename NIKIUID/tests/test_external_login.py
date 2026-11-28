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


class TestExternalGachaPush:
    """外置抽卡页:payload 推共享服务, 链接统一无实例前缀, 资产相对路径。"""

    def _data(self, suits):
        return {"state": {"suitCardListData": suits, "reasonaceCardData": {"ownedSuitIds": []}, "userData": {}}}

    def _suit(self, suit_id):
        import json as _json

        return {
            "suit_id": str(suit_id),
            "level": 5,
            "card_type": 2,
            "card_pool_id": "2",
            "name": [{"lang": "zh-cn", "text": f"套装{suit_id}"}],
            "card_pool_name": [{"lang": "zh-cn", "text": f"池{suit_id}"}],
            "preview_image": f"https://cdn.example.com/s_{suit_id}.png",
            "card_start_timestamp": 1700000000,
            "totalDrawNum": 139,
            "averageDrawNum": 14.9,
            "collectedCount": 10,
            "evolutionCount": 2,
            "evolutionTotal": 3,
            "cloths": _json.dumps(
                [
                    {
                        "cloth_id": f"1{suit_id}{i:02d}",
                        "display_type": "头部",
                        "image": f"https://cdn.example.com/c_{suit_id}_{i}.png",
                    }
                    for i in range(2)
                ]
            ),
            "clothDetails": [
                {
                    "clothId": f"1{suit_id}{i:02d}",
                    "name": "",
                    "displayType": "头部",
                    "image": f"https://cdn.example.com/c_{suit_id}_{i}.png",
                    "drawNumFirst": 10,
                    "drawNumSecond": 0,
                }
                for i in range(2)
            ],
        }

    @pytest.mark.asyncio
    async def test_external_push_builds_uniform_link(self, monkeypatch):
        """外置模式: 推送成功 → 链接 = {NikiLoginUrl}/niki/gacha/{token}, 资产 URL 相对路径。"""
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router as gpr

        pushed: dict = {}

        async def fake_push(base_url, token, payload):
            pushed["base"] = base_url
            pushed["token"] = token
            pushed["payload"] = payload
            return ["cloth/x.webp"]

        uploaded: list[str] = []

        async def fake_upload(base_url, missing, resolve):
            uploaded.extend(missing)
            return len(missing)

        monkeypatch.setattr(gpr.external_push, "push_page", fake_push)
        monkeypatch.setattr(gpr.external_push, "upload_assets", fake_upload)
        monkeypatch.setattr(gpr, "bulk_download_icons", lambda *a, **k: None, raising=False)

        async def _noop_convert(*a, **k):
            return True

        monkeypatch.setattr(gpr, "convert_png_to_webp", _noop_convert, raising=False)
        monkeypatch.setattr(gpr, "bulk_convert_webp", lambda *a, **k: None, raising=False)

        ok, msg = await gpr._create_gacha_page_external(self._data([self._suit("201")]), None, lambda uid: None)
        assert ok is True
        assert pushed["base"] == "https://login.example.com"
        assert "https://login.example.com/niki/gacha/" in msg
        assert "/niki/gacha/" in msg
        # 资产 URL 必须是相对路径(服务端统一供图)
        first_pool = pushed["payload"]["pools"][0]
        cloth = first_pool["suits"][0]["cloths"][0]
        assert cloth["image"].startswith("/niki/gacha/asset/cloth/")
        assert uploaded == ["cloth/x.webp"]
        # 推送模式下不写本地 _PAGE_CACHE(页面由服务端出)
        token = msg.split("/niki/gacha/")[1].splitlines()[0].strip()
        assert gpr._PAGE_CACHE.get(token) is None

    @pytest.mark.asyncio
    async def test_external_push_failure_reports_unavailable(self, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router as gpr
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_login.transport import TransportError as TE

        async def fail_push(base_url, token, payload):
            raise TE("down")

        monkeypatch.setattr(gpr.external_push, "push_page", fail_push)
        ok, msg = await gpr._create_gacha_page_external(self._data([self._suit("202")]), None, lambda uid: None)
        assert ok is False
        assert "暂不可用" in msg

    @pytest.mark.asyncio
    async def test_external_push_requires_login_url(self, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router as gpr

        async def no_push(*a, **k):
            raise AssertionError("未配置 URL 不应推送")

        monkeypatch.setattr(gpr.external_push, "push_page", no_push)
        monkeypatch.setattr(
            gpr.NikiConfig, "get_config", lambda k: _FakeConfig("") if k == "NikiLoginUrl" else _FakeConfig("sse")
        )
        ok, msg = await gpr._create_gacha_page_external(self._data([self._suit("203")]), None, lambda uid: None)
        assert ok is False
        assert "登录页面URL" in msg

    @pytest.mark.asyncio
    async def test_create_gacha_page_routes_external(self, monkeypatch):
        """create_gacha_page 按 transport 分流: 外置走推送, 不碰本地缓存。"""
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router as gpr

        called = {"external": 0}

        async def fake_ext(data, info, fn):
            called["external"] += 1
            return True, "external"

        monkeypatch.setattr(gpr, "_create_gacha_page_external", fake_ext)
        ok, msg = await gpr.create_gacha_page(self._data([self._suit("204")]), None, lambda uid: None)
        assert called["external"] == 1 and msg == "external"

        monkeypatch.setattr(gpr.NikiConfig, "get_config", lambda k: _FakeConfig("local"))
        ok, msg = await gpr.create_gacha_page(self._data([self._suit("205")]), None, lambda uid: None)
        assert called["external"] == 1  # local 模式不再进外置分支


class TestExternalPushProtocol:
    """external_push 本体: 签名 scope 与服务端口径一致、非协议响应兜底。"""

    def _mock(self, monkeypatch, handler):
        import httpx as _httpx

        real_cls = _httpx.AsyncClient

        def factory(*args, **kwargs):
            kwargs.pop("trust_env", None)
            return real_cls(transport=_httpx.MockTransport(handler), **kwargs)

        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import external_push as ep

        monkeypatch.setattr(ep.httpx, "AsyncClient", factory)
        return ep

    @pytest.mark.asyncio
    async def test_push_signs_with_gacha_scope(self, monkeypatch):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured["path"] = request.url.path
            captured["body"] = _json.loads(request.content)
            return httpx.Response(200, json={"ok": True, "missing": ["cloth/a.webp", 1, None]})

        ep = self._mock(monkeypatch, handler)
        missing = await ep.push_page("login.example.com/", "tok-1234567890abcdef", {"pools": []})
        assert captured["path"] == "/niki/gacha/push"
        body = captured["body"]
        assert body["sig"] == transport_mod._sign(["gacha", "tok-1234567890abcdef", str(body["ts"])])
        # 非字符串元素被过滤
        assert missing == ["cloth/a.webp"]

    @pytest.mark.asyncio
    async def test_push_rejects_non_json_response(self, monkeypatch):
        ep = self._mock(monkeypatch, lambda req: httpx.Response(200, content=b"<html>gateway</html>"))
        with pytest.raises(transport_mod.TransportError, match="非协议数据"):
            await ep.push_page("https://x.example.com", "tok-1234567890abcdef", {})

    @pytest.mark.asyncio
    async def test_upload_batches_with_gbatch_scope(self, monkeypatch, tmp_path):
        """批量上传: 32 文件/批, sig=HMAC("gbatch|ts"), b64 编码内容入批。"""
        import json as _json
        import base64 as _b64

        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = _json.loads(request.content)
            captured.append(body)
            return httpx.Response(200, json={"ok": True, "stored": len(body["files"])})

        ep = self._mock(monkeypatch, handler)
        # 70 个文件 → 3 批(32/32/6)
        paths = {}
        for i in range(70):
            f = tmp_path / f"a{i}.webp"
            f.write_bytes(b"w" * (i + 1))
            paths[f"cloth/a{i}.webp"] = f

        n = await ep.upload_assets("https://x.example.com", list(paths), lambda key: paths.get(key))
        assert n == 70
        assert len(captured) == 3
        for batch in captured:
            assert batch["sig"] == ep._sign(["gbatch", str(batch["ts"])])
            assert len(batch["files"]) <= 32
        assert captured[0]["files"][0]["data_b64"] == _b64.b64encode(b"w").decode()

    @pytest.mark.asyncio
    async def test_upload_skips_unresolvable(self, monkeypatch, tmp_path):
        ep = self._mock(monkeypatch, lambda req: httpx.Response(200, json={"ok": True, "stored": 1}))
        f = tmp_path / "ok.webp"
        f.write_bytes(b"x")

        async def _no_run():  # 不应发出任何请求
            raise AssertionError("全部不可解析不应发请求")

        n = await ep.upload_assets("https://x.example.com", ["cloth/gone.webp"], lambda key: None)
        assert n == 0
        n2 = await ep.upload_assets("https://x.example.com", ["cloth/ok.webp"], lambda key: f)
        assert n2 == 1
