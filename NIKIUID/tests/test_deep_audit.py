# -*- coding: utf-8 -*-
"""深度审计(2026-11-27)确认缺陷的回归用例。

每条用例对应一个已确认并修复的缺陷, 类/函数注释写明缺陷现象与根因。
网络一律用假会话(routes 按 URL 末两段路由), 不出网。
"""

import io
import json
import asyncio
import threading
from types import SimpleNamespace
from pathlib import Path

import pytest
import aiohttp
from PIL import Image
from starlette.testclient import TestClient

from gsuid_core.sv import SL
from gsuid_core.models import Event
from gsuid_core.web_app import app
from gsuid_core.plugins.NIKIUID.NIKIUID import (
    niki_login,
    niki_refresh,
    niki_stamina,
    niki_blessing,
    niki_calendar,
    niki_resources,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.utils import (
    utils as nutils,
    render_image as ri,
    storage_cache,
    storage_assets,
    render_journal_card as rjc,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.niki_login import login_service
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.auth import credential_store as cs
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.resource import RESOURCE_PATH as rp
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services import (
    explore_service,
    journal_service,
    refresh_service,
    stamina_service,
    blessing_service,
    draw_num_service as dns,
    resonance_service,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.auth.crypto import _pkcs7_unpad
from gsuid_core.plugins.NIKIUID.NIKIUID.niki_login.login_service import (
    LOGIN_CACHE,
    LoginState,
    perform_login,
    send_login_sms,
    _password_login_flow,
    perform_login_password,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.tests.test_star_crown_suit import _suit, _gacha
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_wardrobe_card import build_wardrobe_context

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, status=200, json_data=None, raw=b""):
        self.status = status
        self._json = json_data
        self._raw = raw

    async def json(self, **kwargs):
        return self._json

    async def read(self):
        # post_myl_api 统一走 read(); 只有 json_data 的响应用它合成原始字节
        return self._raw or json.dumps(self._json).encode()

    async def text(self):
        return self._raw.decode("utf-8")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _lookup(routes: dict[str, _Resp], url: str) -> _Resp:
    """按路径后缀匹配路由(键形如 "user/info/get"); 没命中按 HTTP 500 处理。"""
    path = url.split("?")[0]
    for key, resp in routes.items():
        if path == key or path.endswith("/" + key):
            return resp
    return _Resp(status=500)


class FakeSession:
    """按 URL 末两段路由的假 aiohttp 会话; 记录请求次数与最大并发。"""

    def __init__(self, routes: dict[str, _Resp], latency: float = 0.0):
        self.routes = routes
        self.latency = latency
        self.calls: list[str] = []
        self.inflight = 0
        self.max_inflight = 0

    def post(self, url, **kwargs):
        return _FakeCtx(self, url)

    def get(self, url, **kwargs):
        return _FakeCtx(self, url)


class _FakeCtx:
    def __init__(self, sess: FakeSession, url: str):
        self.sess = sess
        self.url = url
        self.resp: _Resp | None = None

    async def __aenter__(self):
        self.sess.inflight += 1
        self.sess.max_inflight = max(self.sess.max_inflight, self.sess.inflight)
        self.sess.calls.append(self.url)
        if self.sess.latency:
            await asyncio.sleep(self.sess.latency)
        self.resp = _lookup(self.sess.routes, self.url)
        return self.resp

    async def __aexit__(self, *exc):
        self.sess.inflight -= 1
        return False


class FakeBot:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, msg, **kwargs):
        self.sent.append(msg)


class FakeEv:
    def __init__(self, text="", group_id=None, user_id="10001", bot_id="nb2"):
        self.text = text
        self.group_id = group_id
        self.user_id = user_id
        self.bot_id = bot_id


def _png_bytes(size=(64, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (200, 30, 90, 255)).save(buf, "PNG")
    return buf.getvalue()


def _echo_decompress(raw: bytes) -> bytes:
    """测试环境不一定装了 python-snappy: 用「原样返回」替身, 响应体直接给 JSON。"""
    return raw


# ---------------------------------------------------------------------------
# 1. 祝福闪光页码
# ---------------------------------------------------------------------------


class TestBlessingPageArg:
    """缺陷: nk闪光3 / nk祝福闪光2 的页码从未生效, 永远渲染第 1 页。

    根因: core 的 on_regex 用带 ^$ 锚点的 pattern 匹配「去前缀后的正文」并把分组放进
    ev.regex_group; ev.text 是同一 pattern 切分**原文**的结果, 锚定 pattern 切不动
    "nk闪光3", ev.text 恒等于原文, 处理器再 match 必然失配。
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw,expected",
        [("nk闪光3", 3), ("nk祝福闪光2", 2), ("nk闪光 12", 12), ("nkzhsg", 1), ("niki闪光", 1)],
    )
    async def test_page_parsed_through_real_host_trigger(self, raw, expected):
        triggers = SL.lst["niki祝福闪光"].TL["regex"]
        for trig in triggers.values():
            if trig.check_command(Event(raw_text=raw)):
                ev = await trig.get_command(Event(raw_text=raw))
                assert niki_blessing._parse_page(ev) == expected
                return
        pytest.fail(f"real host trigger did not match {raw!r}")

    def test_fallback_without_regex_group(self):
        assert niki_blessing._parse_page(Event(raw_text="闪光4")) == 4
        assert niki_blessing._parse_page(Event(raw_text="闪光")) == 1


# ---------------------------------------------------------------------------
# 2. 页头抽数口径
# ---------------------------------------------------------------------------


class TestHeaderDrawTotals:
    """缺陷: 衣橱图页头「全池总抽数 / 单件均耗」比单套数据多算一次 +1。

    根因: totalDrawNum 在 11-01 数值层重构后已是 Σ(times+1), 页头仍按初版口径
    再加 collectedCount。线上对照(10529): 总计 179 / 平均 17.9。
    """

    def _live_data(self) -> dict:
        note = {"info_from_self": {"gacha_list": _gacha(), "suit_list": ["10529", "1052902"]}}
        draw_map = dns.parse_note_book_info_with_suit_list(note, [_suit()])
        suits = dns.merge_draw_info_to_suit_card_list([_suit()], draw_map)
        return {"state": {"suitCardListData": suits, "reasonaceCardData": {"ownedSuitIds": ["10529"]}}}

    def test_wardrobe_header_matches_live_page(self):
        ctx = build_wardrobe_context(self._live_data(), "limited_8", None, None, "all", 1, 99)
        assert ctx["clothes"][0]["totalDrawNum"] == 179
        assert ctx["total_collected"] == 10
        # 修复前: 189 / 18.9
        assert ctx["total_draws"] == 179
        assert ctx["avg_draw"] == 17.9
        assert ctx["clothes"][0]["actualDrawCount"] == 179

    def test_journal_fallback_stats_no_double_bump(self):
        suits = [
            {
                "level": 5,
                "card_type": 2,
                "card_pool_id": "83",
                "totalDrawNum": 179,
                "collectedCount": 10,
            }
        ]
        stats = rjc._compute_reso_stats(suits, {})
        # 修复前: avg 18.9
        assert stats["limited_5"] == {"total": 1, "collected": 1, "pieces": 10, "avg": 17.9}


class TestTemplateGlyphs:
    """缺陷: ◐ / ✦ 在 pytakumi + MiSans 下渲染成豆腐块(主抽卡模板「◐ 收集中」实锤)。

    2026-11-27 用 render_html_to_bytes 逐字符探针验证: ★ ☆ ✓ ◆ 正常, ◐ ✦ 为 □。
    """

    TOFU = {"\u25d0", "\u2726"}  # ◐ ✦

    def test_image_templates_have_no_tofu_glyphs(self):
        browser_pages = {"login.html", "done.html", "niki_gacha_page.html"}
        offenders = []
        for path in sorted(rp.TEMPLATE_PATH.glob("*.html")):
            if path.name in browser_pages:
                continue
            text = path.read_text(encoding="utf-8")
            for glyph in self.TOFU & set(text):
                offenders.append((path.name, f"U+{ord(glyph):04X}"))
        assert offenders == []

    def test_couture_spotlight_status_uses_renderable_star(self):
        html = rp.TEMPLATE_PATH.joinpath("wardrobe_couture.html").read_text(encoding="utf-8")
        assert "☆ 收集中" in html


# ---------------------------------------------------------------------------
# 3. 登录假成功 / 刷新失败语义
# ---------------------------------------------------------------------------

_TOKEN_INFO = {"token": "tok", "openid": "open-x"}


def _ok_save_token(**kwargs):
    return SimpleNamespace(**kwargs)


def _journal_payload() -> dict:
    return {
        "login_info": {"user_info": {"role": {"uid": 101, "nickname": "搭配师", "level": 9}}},
        "journal_data": {"state": {"userData": {}}},
        "map_data": {},
    }


@pytest.mark.asyncio
class TestLoginNotLoggedInIsNotSuccess:
    """缺陷: token 落库失败(旧库 schema 不兼容 / 写超时)时两条登录路径都回报
    「登录凭证已保存, 但数据刷新失败」, 且仍把密码存下来供自动登录。"""

    async def test_refresh_reports_credential_not_saved(self, monkeypatch):
        async def boom(**kwargs):
            raise RuntimeError("IntegrityError: NOT NULL constraint failed: nikiuser.token")

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", boom)
        result = await refresh_service.refresh_user_data(user_id="u", bot_id="b", token_info=_TOKEN_INFO)
        assert result["success"] is False
        assert result["credential_saved"] is False
        assert "保存失败" in result["refresh_status"]

    async def test_password_flow_treats_it_as_login_failure(self, monkeypatch):
        async def boom(**kwargs):
            raise RuntimeError("database is locked")

        async def fake_login(account, password):
            return {"token": "tok", "openid": "open-x"}

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", boom)
        monkeypatch.setattr(login_service, "passport_login", fake_login)
        ok, text = await _password_login_flow(user_id="u", bot_id="b", account="a", password="p")
        assert ok is False
        assert "保存失败" in text

    async def test_chat_login_does_not_persist_password(self, monkeypatch):
        async def boom(**kwargs):
            raise RuntimeError("IntegrityError")

        async def fake_login(account, password):
            return {"token": "tok", "openid": "open-x"}

        saved: list[dict] = []

        async def fake_save(**kwargs):
            saved.append(kwargs)

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", boom)
        monkeypatch.setattr(login_service, "passport_login", fake_login)
        monkeypatch.setattr(login_service.NikiCredential, "save_credential", fake_save)
        bot = FakeBot()
        await login_service.login_by_password(bot, FakeEv(), "a", "p")
        assert saved == []
        assert any("保存失败" in msg for msg in bot.sent)
        assert not any("自动登录" in msg for msg in bot.sent)

    async def test_web_login_marks_session_failed(self, monkeypatch):
        async def boom(**kwargs):
            raise RuntimeError("IntegrityError")

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", boom)
        state = LoginState(user_id="u", bot_id="b", group_id=None)
        LOGIN_CACHE.set("tok-cred-fail", state)
        await login_service._refresh_login_state("tok-cred-fail", state, dict(_TOKEN_INFO))
        assert state.status == "failed"
        assert state.ok is False
        assert "保存失败" in state.msg

    async def test_fetch_failure_after_save_is_still_login_success(self, monkeypatch):
        """token 已落库、只是数据没刷下来: 维持原有口径(算登录成功, 带原因)。"""

        async def ok_save(**kwargs):
            return None

        async def no_data(**kwargs):
            return None

        async def fake_login(account, password):
            return dict(_TOKEN_INFO)

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", ok_save)
        monkeypatch.setattr(refresh_service, "fetch_journal_data", no_data)
        monkeypatch.setattr(login_service, "passport_login", fake_login)  # 不出网
        result = await refresh_service.refresh_user_data(user_id="u", bot_id="b", token_info=_TOKEN_INFO)
        assert result["success"] is False
        assert result["credential_saved"] is True
        ok, text = await _password_login_flow(user_id="u", bot_id="b", account="a", password="p")
        assert ok is True


class TestRefreshFailureReason:
    """缺陷: nk刷新 失败一律回「token 可能已过期」, 服务层给出的具体原因被丢弃。"""

    def test_message_carries_reason(self):
        msg = niki_refresh.RefreshMsg.failed({"refresh_status": "数据刷新失败：共鸣数据接口异常，请稍后重试"})
        assert "共鸣数据接口异常" in msg
        assert niki_refresh.RefreshMsg.failed({}) == niki_refresh.RefreshMsg.FAILED


@pytest.mark.asyncio
class TestUidNoneGuard:
    """缺陷: role.uid 显式为 null 时 str(None) → 目录名 "None", 头像全写进同一个目录。"""

    async def test_uid_falls_back_to_openid(self, monkeypatch):
        async def ok_save(**kwargs):
            return None

        async def role_uid_none(**kwargs):
            payload = _journal_payload()
            payload["login_info"]["user_info"]["role"]["uid"] = None
            return payload

        async def ok_update(**kwargs):
            return True

        saved: list[tuple] = []

        async def capture_save(_dir, uid, openid, data, log=None):
            saved.append((uid, openid))

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", ok_save)
        monkeypatch.setattr(refresh_service.NikiUser, "update_profile", ok_update)
        monkeypatch.setattr(refresh_service, "fetch_journal_data", role_uid_none)
        monkeypatch.setattr(refresh_service, "save_cached_data", capture_save)
        result = await refresh_service.refresh_user_data(user_id="u", bot_id="b", token_info=_TOKEN_INFO)
        assert result["success"] is True
        assert saved == [("open-x", "open-x")]


# ---------------------------------------------------------------------------
# 4. 共鸣接口失败 / 缓存结构
# ---------------------------------------------------------------------------


_SUIT_LIST_OK = _Resp(
    json_data={"code": 0, "data": {"list": [{"suit_id": 1, "level": 5, "card_type": 2, "cloths": "[]"}]}}
)
_NOTE_OK = _Resp(raw=json.dumps({"info_from_self": {"suit_list": [1], "gacha_list": []}}).encode())
_USER_OK = _Resp(json_data={"code": 0, "data": {"role": {"uid": 7, "nickname": "n", "level": 3}}})


class TestResonanceFailure:
    """缺陷: suit/list 或 note/book/info 整体失败时返回空结构, 刷新被判成功,
    空衣橱覆盖掉旧缓存(衣橱/手账刷成一片空白)。"""

    @pytest.mark.asyncio
    async def test_suit_list_http_error_returns_none(self, monkeypatch):
        monkeypatch.setattr(resonance_service, "get_api_session", lambda: FakeSession({"suit/list": _Resp(500)}))
        assert await resonance_service.fetch_resonance_with_api("t", "o") is None

    @pytest.mark.asyncio
    async def test_suit_list_bad_code_returns_none(self, monkeypatch):
        bad = _Resp(json_data={"code": 401, "info": "token expired"})
        monkeypatch.setattr(resonance_service, "get_api_session", lambda: FakeSession({"suit/list": bad}))
        assert await resonance_service.fetch_resonance_with_api("t", "o") is None

    @pytest.mark.asyncio
    async def test_note_decompress_failure_returns_none(self, monkeypatch):
        # 响应体不是合法 snappy: 无论本机装没装 python-snappy 都必须判失败
        routes = {"suit/list": _SUIT_LIST_OK, "note/book/info": _Resp(raw=b"<html>502 Bad Gateway</html>")}
        monkeypatch.setattr(resonance_service, "get_api_session", lambda: FakeSession(routes))
        assert await resonance_service.fetch_resonance_with_api("t", "o") is None

    @pytest.mark.asyncio
    async def test_success_path_returns_data(self, monkeypatch):
        routes = {"suit/list": _SUIT_LIST_OK, "note/book/info": _NOTE_OK}
        monkeypatch.setattr(resonance_service, "get_api_session", lambda: FakeSession(routes))
        monkeypatch.setattr(resonance_service, "decompress_snappy_payload", _echo_decompress)
        data = await resonance_service.fetch_resonance_with_api("t", "o")
        assert data is not None
        assert data["ownedSuitIds"] == ["1"]
        assert data["userSelfStats"]["login_days"] == 0


class TestJournalFetch:
    def _patch_non_resonance(self, monkeypatch, session: FakeSession | None = None):
        session = session or FakeSession(
            {
                "user/info/get": _USER_OK,
                "map/user/info": _Resp(json_data={"code": 0, "data": {"star": []}}),
                "map/catalog/list": _Resp(json_data={"code": 0, "data": {"list": []}}),
            }
        )
        monkeypatch.setattr(journal_service, "get_api_session", lambda: session)
        monkeypatch.setattr(journal_service, "fetch_explore_res_max", _async_returns({"whimsystar_max": 378}))
        monkeypatch.setattr(journal_service, "fetch_resource_map", _async_returns({}))
        return session

    @pytest.mark.asyncio
    async def test_resonance_failure_raises_fetch_error(self, monkeypatch):
        self._patch_non_resonance(monkeypatch)
        monkeypatch.setattr(journal_service, "fetch_resonance_with_api", _async_returns(None))
        with pytest.raises(journal_service.JournalFetchError):
            await journal_service.fetch_journal_data("t", "o")

    @pytest.mark.asyncio
    async def test_refresh_keeps_old_cache_when_resonance_fails(self, monkeypatch):
        async def ok_save(**kwargs):
            return None

        monkeypatch.setattr(refresh_service.NikiUser, "save_token", ok_save)

        async def raises(**kwargs):
            raise journal_service.JournalFetchError("共鸣数据接口异常，请稍后重试")

        saved: list = []

        async def capture_save(*args, **kwargs):
            saved.append(args)

        monkeypatch.setattr(refresh_service, "fetch_journal_data", raises)
        monkeypatch.setattr(refresh_service, "save_cached_data", capture_save)
        result = await refresh_service.refresh_user_data(user_id="u", bot_id="b", token_info=_TOKEN_INFO)
        assert result["success"] is False
        assert result["credential_saved"] is True
        assert "共鸣数据接口异常" in result["refresh_status"]
        assert saved == []

    @pytest.mark.asyncio
    async def test_requests_run_concurrently(self, monkeypatch):
        """刷新链路原来是 11 个请求串行; 现在互不依赖的请求并发发出。"""
        session = FakeSession(
            {
                "user/info/get": _USER_OK,
                "main/suit/list": _SUIT_LIST_OK,
                "note/book/info": _NOTE_OK,
                "map/user/info": _Resp(json_data={"code": 0, "data": {"star": []}}),
                "map/catalog/list": _Resp(json_data={"code": 0, "data": {"list": []}}),
                "map/stage/spawner/list": _Resp(raw=b"{}"),
                "map/spawner/list": _Resp(raw=b"{}"),
            },
            latency=0.05,
        )
        for mod in (journal_service, resonance_service, explore_service):
            monkeypatch.setattr(mod, "get_api_session", lambda: session)
        monkeypatch.setattr(resonance_service, "decompress_snappy_payload", _echo_decompress)
        monkeypatch.setattr(explore_service, "_decode_snappy_json", lambda raw: json.loads(raw))
        result = await journal_service.fetch_journal_data("t", "o")
        assert result is not None
        assert result["journal_data"]["state"]["suitCardListData"]
        # user/info + suit/list + note/book + map/user/info + catalog + (stage + 3×(catalog+spawner)) + KV = 13
        assert len(session.calls) == 13
        assert session.max_inflight >= 4

    @pytest.mark.asyncio
    async def test_cached_blob_not_triplicated_and_has_no_token(self, monkeypatch):
        """缺陷: suitCardListData 在缓存里存了 3 份; access token 明文又存了一份且无人读取。"""
        self._patch_non_resonance(monkeypatch)
        resonance = _resonance_dict()
        monkeypatch.setattr(journal_service, "fetch_resonance_with_api", _async_returns(resonance))
        result = await journal_service.fetch_journal_data("t", "o")
        state = result["journal_data"]["state"]
        assert state["reasonaceCardData"] == {"ownedSuitIds": ["10529"], "poolStats": resonance["poolStats"]}
        assert state["suitCardListData"] == resonance["suitCardListData"]
        assert "resonance_data" not in result
        assert "token" not in result["login_info"]
        assert result["login_info"]["openid"] == "o"

    @pytest.mark.asyncio
    async def test_old_cache_token_is_stripped_on_load(self, monkeypatch):
        row = SimpleNamespace(data=json.dumps({"login_info": {"token": "leak", "openid": "o"}}))
        monkeypatch.setattr(storage_cache.NikiJournalData, "get_by_openid", _async_returns(row))
        data = await storage_cache.load_cached_data(Path("."), "o")
        assert data["login_info"] == {"openid": "o"}


def _resonance_dict() -> dict:
    note = {"info_from_self": {"gacha_list": _gacha(), "suit_list": ["10529", "1052902"]}}
    draw_map = dns.parse_note_book_info_with_suit_list(note, [_suit()])
    suits = dns.merge_draw_info_to_suit_card_list([_suit()], draw_map)
    stats = dns.serialize_pool_stats(dns.compute_pool_stats(suits, draw_map, {"10529", "1052902"}))
    return {
        "suitCardListData": suits,
        "ownedSuitIds": ["10529"],
        "userSelfStats": {"login_days": 3},
        "poolStats": stats,
    }


class TestExploreRequests:
    @pytest.mark.asyncio
    async def test_world_requests_run_concurrently(self, monkeypatch):
        """缺陷: 刷点/目录 7 个请求逐个等; 现在并发。"""
        session = FakeSession(
            {
                "map/stage/spawner/list": _Resp(raw=b"{}"),
                "map/catalog/list": _Resp(json_data={"code": 0, "data": {"list": []}}),
                "map/spawner/list": _Resp(raw=b"{}"),
            },
            latency=0.05,
        )
        monkeypatch.setattr(explore_service, "get_api_session", lambda: session)
        monkeypatch.setattr(explore_service, "_decode_snappy_json", lambda raw: json.loads(raw))
        await explore_service.fetch_resource_map("t", "o", map_user_info={"star": []})
        assert session.max_inflight >= 4
        assert len(session.calls) == 7

    @pytest.mark.asyncio
    async def test_res_max_cached_across_calls(self, monkeypatch):
        """缺陷: 静态分母文件每次刷新都重新拉。"""
        monkeypatch.setattr(explore_service, "_res_max_cache", None)
        session = FakeSession({"manifest-not": _Resp()})
        session.routes[explore_service.EXPLORE_RES_MAX_URL.split("/")[-1]] = _Resp(
            json_data={"exploreResMax": {"dew_max": "1993"}}
        )
        monkeypatch.setattr(explore_service, "get_api_session", lambda: session)
        first = await explore_service.fetch_explore_res_max()
        second = await explore_service.fetch_explore_res_max()
        assert first == second == {"dew_max": 1993}
        assert len(session.calls) == 1


# ---------------------------------------------------------------------------
# 5. 登录网页接口防滥用
# ---------------------------------------------------------------------------


class TestSmsRateLimit:
    """缺陷: 任何聊天用户发「nk登录」就能拿到合法会话, 之后可无限制调用发短信接口。"""

    @pytest.fixture
    def sms(self, monkeypatch):
        sent: list[str] = []

        async def fake_sms(mobile, device_id=None):
            sent.append(mobile)
            return {"success": True, "device_id": device_id}

        monkeypatch.setattr(login_service, "send_sms_code", fake_sms)
        return sent

    @pytest.mark.asyncio
    async def test_cooldown_and_mobile_binding(self, sms):
        state = LoginState(user_id="sms-u1", bot_id="b", group_id=None)
        LOGIN_CACHE.set("sms-1", state)
        assert (await send_login_sms("sms-1", "13800000000")).ok
        second = await send_login_sms("sms-1", "13800000000")
        assert not second.ok and "频繁" in second.msg
        state.sms_last_at -= login_service._SMS_MIN_INTERVAL_S + 1
        other = await send_login_sms("sms-1", "13900000000")
        assert not other.ok and "一个登录会话" in other.msg
        assert sms == ["13800000000"]

    @pytest.mark.asyncio
    async def test_first_send_not_blocked_on_fresh_clock(self, monkeypatch, sms):
        """回归: 哨兵曾是 0.0 —— 容器里 monotonic() 是开机秒数, 刚开机时首次发送被判"过于频繁"。"""
        fake_now = {"t": 5.0}
        monkeypatch.setattr(login_service.time, "monotonic", lambda: fake_now["t"])
        state = LoginState(user_id="sms-u0", bot_id="b", group_id=None)
        LOGIN_CACHE.set("sms-0", state)
        assert (await send_login_sms("sms-0", "13800000000")).ok
        assert not (await send_login_sms("sms-0", "13800000000")).ok  # 紧接着的发第二次要冷却
        fake_now["t"] += login_service._SMS_MIN_INTERVAL_S + 1
        assert (await send_login_sms("sms-0", "13800000000")).ok

    @pytest.mark.asyncio
    async def test_session_cap(self, sms):
        state = LoginState(user_id="sms-u2", bot_id="b", group_id=None)
        LOGIN_CACHE.set("sms-2", state)
        for _ in range(login_service._SMS_MAX_PER_SESSION):
            assert (await send_login_sms("sms-2", "13800000000")).ok
            state.sms_last_at -= 61
        blocked = await send_login_sms("sms-2", "13800000000")
        assert not blocked.ok and "上限" in blocked.msg

    @pytest.mark.asyncio
    async def test_user_cap_survives_new_sessions(self, sms):
        """失败会话可换新链接重开: 按用户的小时配额不能被换会话绕过。"""
        results = []
        for i in range(login_service._SMS_MAX_PER_USER_HOUR + 3):
            state = LoginState(user_id="sms-u3", bot_id="b", group_id=None)
            LOGIN_CACHE.set(f"sms-3-{i}", state)
            results.append((await send_login_sms(f"sms-3-{i}", "13800000000")).ok)
        assert results.count(True) == login_service._SMS_MAX_PER_USER_HOUR
        assert results[-1] is False


class TestLoginAttemptLimit:
    @pytest.mark.asyncio
    async def test_sms_login_failures_capped_per_session(self, monkeypatch):
        async def always_fail(mobile, code, device_id=None):
            return None

        monkeypatch.setattr(login_service, "sms_login", always_fail)
        state = LoginState(user_id="fail-u1", bot_id="b", group_id=None)
        LOGIN_CACHE.set("fail-1", state)
        for _ in range(login_service._LOGIN_MAX_FAIL_PER_SESSION):
            assert not (await perform_login("fail-1", "13800000000", "123456")).ok
        blocked = await perform_login("fail-1", "13800000000", "123456")
        assert not blocked.ok and "次数过多" in blocked.msg

    @pytest.mark.asyncio
    async def test_password_failures_capped_per_user(self, monkeypatch):
        async def always_fail(account, password):
            return None

        monkeypatch.setattr(login_service, "passport_login", always_fail)
        results = []
        for i in range(login_service._LOGIN_MAX_FAIL_PER_USER_HOUR + 2):
            state = LoginState(user_id="pwd-u1", bot_id="b", group_id=None)
            LOGIN_CACHE.set(f"pwd-{i}", state)
            results.append((await perform_login_password(f"pwd-{i}", "acc", "bad", False)).ok)
        assert results.count(False) == len(results)

    @pytest.mark.asyncio
    async def test_sms_quota_is_separate_from_password_quota(self, monkeypatch):
        """自动登录密码过期只会耗密码配额, 不能连带把短信登录也锁死。"""
        login_service._pwd_fail_marks["sep-u"] = [999999999.0] * login_service._LOGIN_MAX_FAIL_PER_USER_HOUR
        state = LoginState(user_id="sep-u", bot_id="b", group_id=None)
        assert login_service._login_block_reason(state, "13800000000") == ""
        assert "频繁" in login_service._login_block_reason(state)

    @pytest.mark.asyncio
    async def test_chat_password_flow_shares_user_quota(self, monkeypatch):
        async def always_fail(account, password):
            return None

        monkeypatch.setattr(login_service, "passport_login", always_fail)
        for _ in range(login_service._LOGIN_MAX_FAIL_PER_USER_HOUR):
            ok, _text = await _password_login_flow(user_id="chat-u", bot_id="b", account="a", password="p")
            assert ok is False
        ok, text = await _password_login_flow(user_id="chat-u", bot_id="b", account="a", password="p")
        assert ok is False and "频繁" in text


class TestLoginCommandParsing:
    """缺陷: 文档说支持「账号 密码」, 实现先删光空格再切 —— 空格分隔不可用;
    密码含逗号时被截断成前半段。"""

    def _run(self, monkeypatch, ev):
        calls: list[tuple] = []

        async def fake_login(bot, ev, account, password):
            calls.append((account, password))

        async def fake_request(bot, ev):
            calls.append("link")

        monkeypatch.setattr(niki_login, "login_by_password", fake_login)
        monkeypatch.setattr(niki_login, "request_login", fake_request)
        bot = FakeBot()
        asyncio.run(niki_login.niki_login_cmd(bot, ev))
        return calls, bot

    def test_space_separated_keeps_inner_spaces(self, monkeypatch):
        calls, _ = self._run(monkeypatch, FakeEv(text=" 13800000000 my pass word "))
        assert calls == [("13800000000", "my pass word")]

    def test_comma_separated_keeps_commas_in_password(self, monkeypatch):
        calls, _ = self._run(monkeypatch, FakeEv(text="13800000000,p@ss,w0rd"))
        assert calls == [("13800000000", "p@ss,w0rd")]

    def test_quotes_stripped(self, monkeypatch):
        calls, _ = self._run(monkeypatch, FakeEv(text='"13800000000","p w"'))
        assert calls == [("13800000000", "p w")]

    def test_missing_password_is_format_error(self, monkeypatch):
        calls, bot = self._run(monkeypatch, FakeEv(text="13800000000,"))
        assert calls == []
        assert any("格式" in msg for msg in bot.sent)

    def test_no_args_requests_link(self, monkeypatch):
        calls, _ = self._run(monkeypatch, FakeEv(text=""))
        assert calls == ["link"]

    def test_group_refuses_password_login(self, monkeypatch):
        calls, bot = self._run(monkeypatch, FakeEv(text="13800000000,pw", group_id=1))
        assert calls == []
        assert any("私聊" in msg for msg in bot.sent)


class TestLoginRoutesHardening:
    """缺陷: 登录页/状态接口没有 no-store; user_id 未转义; 请求体字段无长度上限。"""

    def test_unknown_token_404_no_store(self):
        client = TestClient(app)
        resp = client.get("/niki/i/not-a-real-token")
        assert resp.status_code == 404
        assert resp.headers["cache-control"] == "no-store"

    def test_login_page_escapes_user_id_and_no_store(self):
        state = LoginState(user_id="<script>x</script>", bot_id="b", group_id=None)
        LOGIN_CACHE.set("route-1", state)
        client = TestClient(app)
        resp = client.get("/niki/i/route-1")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert "<script>x</script>" not in resp.text
        assert "&lt;script&gt;x&lt;/script&gt;" in resp.text

    def test_status_and_done_no_store(self):
        client = TestClient(app)
        assert client.get("/niki/status/route-none").headers["cache-control"] == "no-store"
        assert client.get("/niki/done?auth=abc").headers["cache-control"] == "no-store"

    def test_oversized_payload_rejected(self):
        client = TestClient(app)
        resp = client.post("/niki/sendSmsCode", json={"auth": "x" * 200, "mobile": "1" * 500})
        assert resp.status_code == 422

    def test_login_page_url_strips_trailing_slash(self, monkeypatch):
        monkeypatch.setattr(
            login_service.NikiConfig, "get_config", lambda name: SimpleNamespace(data="https://ex.com/")
        )
        assert asyncio.run(login_service._login_page_url()) == "https://ex.com"
        monkeypatch.setattr(login_service.NikiConfig, "get_config", lambda name: SimpleNamespace(data="ex.com"))
        assert asyncio.run(login_service._login_page_url()) == "https://ex.com"

    def test_auth_token_scoped_to_bot(self):
        LOGIN_CACHE.set("tok-bot-a", LoginState(user_id="u9", bot_id="botA", group_id=None))
        assert login_service._auth_token("u9", "botA") == "tok-bot-a"
        assert login_service._auth_token("u9", "botB") != "tok-bot-a"


class TestLoginUrlNoPublicIpProbe:
    """缺陷(2026-11-28): NikiLoginUrl 留空(Core 默认 HOST 是 0.0.0.0)时, 去event.kurobbs.com /
    api.ipify.org / httpbin.org 探测公网 IP, 把 http://<公网IP>:<端口> 发进聊天 —— 宿主机
    真实 IP 外泄, 用户在明文 HTTP 下提交验证码/密码, 反代或隧道部署下这个地址还打不开。
    """

    @staticmethod
    def _core(monkeypatch, host, login_url=""):
        values = {"HOST": host, "PORT": 8765}
        real = login_service.NikiConfig.get_config
        monkeypatch.setattr(
            login_service.NikiConfig,
            "get_config",
            lambda name: SimpleNamespace(data=login_url) if name == "NikiLoginUrl" else real(name),
        )
        monkeypatch.setattr(login_service.core_config, "get_config", lambda name: values[name])

    @staticmethod
    def _no_network(monkeypatch):
        def boom(*args, **kwargs):
            raise AssertionError("推登录页地址不应发起任何网络请求")

        monkeypatch.setattr(nutils.httpx, "AsyncClient", boom)
        monkeypatch.setattr(aiohttp, "ClientSession", boom)

    def test_public_ip_probe_is_gone(self):
        assert not hasattr(nutils, "get_public_ip")
        assert not hasattr(nutils, "_public_ip_cache")

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "[::]", ""])
    def test_wildcard_host_refuses_without_probing(self, monkeypatch, host):
        self._core(monkeypatch, host)
        self._no_network(monkeypatch)
        with pytest.raises(login_service.LoginUrlUnavailable):
            asyncio.run(login_service._login_page_url())

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("127.0.0.1", "http://localhost:8765"),
            ("localhost", "http://localhost:8765"),
            ("192.168.1.20", "http://192.168.1.20:8765"),
            ("::1", "http://[::1]:8765"),
        ],
    )
    def test_specific_host_still_composes_url(self, monkeypatch, host, expected):
        """本机调试 / 局域网部署: HOST 填的是具体地址, 照原样拼, 不需要配置。"""
        self._core(monkeypatch, host)
        self._no_network(monkeypatch)
        assert asyncio.run(login_service._login_page_url()) == expected

    def test_configured_url_wins_over_wildcard_host(self, monkeypatch):
        self._core(monkeypatch, "0.0.0.0", login_url="https://ex.com/")
        self._no_network(monkeypatch)
        assert asyncio.run(login_service._login_page_url()) == "https://ex.com"

    def test_login_command_tells_admin_to_configure(self, monkeypatch):
        self._core(monkeypatch, "0.0.0.0")
        bot, ev = FakeBot(), FakeEv(group_id="g1")
        asyncio.run(login_service._issue_login_link(bot, ev))
        assert len(bot.sent) == 1
        assert "登录页面URL" in bot.sent[0]
        assert "http://" not in bot.sent[0]
        # 没发链接就不该留下等待中的会话
        assert LOGIN_CACHE.items() == []

    def test_gacha_page_reports_missing_url(self, monkeypatch, tmp_path):
        self._core(monkeypatch, "0.0.0.0")
        ok, text = asyncio.run(page_router.create_gacha_page({}, None, lambda uid: tmp_path / uid))
        assert ok is False
        assert "登录页面URL" in text

    def test_group_link_stays_in_group(self, monkeypatch):
        """产品决定(2026-11-28): 登录链接照旧发在当前群聊里, 不改私聊下发、不限私聊。"""
        self._core(monkeypatch, "0.0.0.0", login_url="https://ex.com")
        monkeypatch.setattr(login_service, "_wait", _async_returns(login_service.LoginResult.fail("stop")))
        bot, ev = FakeBot(), FakeEv(group_id="g1")
        asyncio.run(login_service._issue_login_link(bot, ev))
        # FakeBot 没有 target_send: 链接只能是从 bot.send 发到当前会话的
        assert any("https://ex.com/niki/i/" in msg for msg in bot.sent)


# ---------------------------------------------------------------------------
# 6. 凭证密钥落盘
# ---------------------------------------------------------------------------


class TestCredentialKeyHandling:
    """缺陷: 密钥文件读不出来(占用/权限/磁盘抖动)被当成「密钥损坏」直接重建 ——
    全部已存凭证瞬间变成乱码; 新建时非原子, 两个 core 实例首启会各写各的互相覆盖。"""

    def test_read_error_does_not_regenerate(self, tmp_path, monkeypatch):
        key_file = tmp_path / "credential.key"
        monkeypatch.setattr(cs, "_key_path", lambda: key_file)
        blob = cs.encrypt_text("secret")
        original = key_file.read_bytes()
        real_read = Path.read_bytes

        def flaky(self):
            if self == key_file:
                raise PermissionError("locked")
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", flaky)
        with pytest.raises(PermissionError):
            cs.decrypt_text(blob)
        monkeypatch.setattr(Path, "read_bytes", real_read)
        assert key_file.read_bytes() == original
        assert cs.decrypt_text(blob) == "secret"

    def test_invalid_key_regenerates_with_backup(self, tmp_path, monkeypatch):
        key_file = tmp_path / "credential.key"
        key_file.write_bytes(b"!!!not-a-key!!!")
        monkeypatch.setattr(cs, "_key_path", lambda: key_file)
        assert cs.decrypt_text(cs.encrypt_text("after")) == "after"
        backups = list(tmp_path.glob("credential.key.corrupt-*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == b"!!!not-a-key!!!"

    def test_create_never_overwrites_existing_file(self, tmp_path):
        existing = tmp_path / "k"
        existing.write_bytes(b"mine")
        with pytest.raises(FileExistsError):
            cs._create_key_file(existing)
        assert existing.read_bytes() == b"mine"

    def test_pkcs7_unpad_validates(self):
        assert _pkcs7_unpad(b"abc\x02\x02") == b"abc"
        for bad in (b"", b"abc\x00", b"abc\x11", b"\x05"):
            with pytest.raises(ValueError):
                _pkcs7_unpad(bad)


# ---------------------------------------------------------------------------
# 7. 下载: 时序 / 并发 / 共享客户端
# ---------------------------------------------------------------------------


class TestDownloadResourcesOrdering:
    """缺陷: nk下载资源 把「下载」和「WebP 转码」一起 gather —— 转码跑在下载前面,
    源文件还没落盘就被 is_file() 判成不存在跳过, 首次预热等于白做。"""

    def _patch(self, monkeypatch, tmp_path: Path):
        state = {
            "suitCardListData": [
                {
                    "suit_id": str(i),
                    "preview_image": f"https://cdn/x/suit{i}.png",
                    "cloths": json.dumps([{"cloth_id": "c", "image": "https://cdn/x/cloth.png"}]),
                }
                for i in range(3)
            ],
            "magicBallData": {},
        }
        log = {"converted_before_download": []}

        async def fake_download(urls, folder, *a, **k):
            folder.mkdir(parents=True, exist_ok=True)
            await asyncio.sleep(0.02)  # 模拟网络耗时
            for url in urls:
                (folder / url.rsplit("/", 1)[-1]).write_bytes(_png_bytes())
            return {url: url for url in urls}

        def fake_convert(names, src_dir, dst_dir, *a, **k):
            for name in names:
                if not (src_dir / name).is_file():
                    log["converted_before_download"].append(name)
            dst_dir.mkdir(parents=True, exist_ok=True)
            return asyncio.sleep(0)

        monkeypatch.setattr(niki_resources, "bulk_download_icons", fake_download)
        monkeypatch.setattr(niki_resources, "bulk_convert_webp", fake_convert)
        monkeypatch.setattr(niki_resources, "require_user", _async_returns(SimpleNamespace(openid="o")))
        monkeypatch.setattr(niki_resources, "load_cached_data", _async_returns({"journal_data": {"state": state}}))
        monkeypatch.setattr(niki_resources, "CLOTHS_DIR", tmp_path / "cloths")
        monkeypatch.setattr(niki_resources, "SUITS_DIR", tmp_path / "suits")
        monkeypatch.setattr(niki_resources, "BLESSING_ASSETS_DIR", tmp_path / "blessing")
        for name in ("WEBP_CLOTHS_DIR", "WEBP_SUITS_DIR", "THUMB_CLOTHS_DIR", "THUMB_SUITS_DIR"):
            monkeypatch.setattr(niki_resources, name, tmp_path / name.lower())
        return log

    def test_converts_only_after_downloads(self, monkeypatch, tmp_path):
        log = self._patch(monkeypatch, tmp_path)
        bot = FakeBot()
        asyncio.run(niki_resources.niki_download_resources_cmd(bot, FakeEv()))
        assert log["converted_before_download"] == []
        assert any("资源下载完成" in msg for msg in bot.sent)

    def test_reentrancy_guard(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, tmp_path)
        niki_resources._WARMUP_LOCK = asyncio.Lock()
        bots = [FakeBot() for _ in range(2)]

        async def run():
            first = asyncio.create_task(niki_resources.niki_download_resources_cmd(bots[0], FakeEv()))
            await asyncio.sleep(0.005)
            await niki_resources.niki_download_resources_cmd(bots[1], FakeEv())
            await first

        asyncio.run(run())
        assert any("进行中" in msg for msg in bots[1].sent)
        assert any("资源下载完成" in msg for msg in bots[0].sent)


class TestDownloadConcurrency:
    def test_bulk_download_bounds_concurrency_and_returns_mapping(self, monkeypatch, tmp_path):
        stats = {"inflight": 0, "max": 0}

        async def fake_chunk(chunk, icons_dir, log=None, limit=0):
            stats["inflight"] += 1
            stats["max"] = max(stats["max"], stats["inflight"])
            await asyncio.sleep(0.02)
            stats["inflight"] -= 1
            return {url: url.rsplit("/", 1)[-1] for url in chunk}

        monkeypatch.setattr(blessing_service, "download_blessing_icons", fake_chunk)
        urls = [f"https://cdn/x/{i}.png" for i in range(64)]
        mapping = asyncio.run(blessing_service.bulk_download_icons(urls, tmp_path))
        assert len(mapping) == 64
        # 之前 concurrency 参数是摆设: 组数有多少就并发多少(64/8 = 8 组全放出来)
        assert stats["max"] <= 8
        assert stats["max"] >= 4

    @pytest.mark.asyncio
    async def test_downloads_reuse_shared_client(self, monkeypatch, tmp_path):
        """缺陷: core 的 download() 不传 sess 时每次新建 httpx.AsyncClient 且从不关闭。"""
        seen: list = []

        async def fake_download(url, path, name, sess=None, tag=""):
            seen.append(sess)
            return 200

        monkeypatch.setattr(blessing_service, "download", fake_download)
        monkeypatch.setattr(storage_assets, "download", fake_download)
        await blessing_service.download_blessing_icons(["https://cdn/a.png"], tmp_path)
        await storage_assets.download_suit_images([{"suit_id": "1", "preview_image": "https://cdn/b.png"}], tmp_path)
        client = nutils.get_download_client()
        assert seen == [client, client]
        await client.aclose()

    @pytest.mark.asyncio
    async def test_host_download_accepts_shared_httpx_client(self, tmp_path):
        """core 0.12 起 download() 内部改用 httpx2, 对 httpx v1 客户端是单独的兼容分支。
        插件的 get_download_client() 走的正是这条路径, 而其余用例都把 download 打桩了。"""
        import httpx

        from gsuid_core.utils.download_resource.download_file import download

        def handler(request):
            return httpx.Response(200 if request.url.path.endswith("/ok.png") else 404, content=b"hello")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await download("https://x.test/ok.png", tmp_path, "ok.png", sess=client)
            await download("https://x.test/404.png", tmp_path, "404.png", sess=client)
            assert not client.is_closed  # 客户端归调用方所有, download 不代关
        assert (tmp_path / "ok.png").read_bytes() == b"hello"
        assert not (tmp_path / "404.png").exists()

    @pytest.mark.asyncio
    async def test_close_shared_clients_then_recreate(self):
        session, client = nutils.get_api_session(), nutils.get_download_client()
        await nutils.close_shared_clients()
        assert session.closed
        assert client.is_closed
        assert nutils.get_api_session() is not session
        assert nutils.get_download_client() is not client
        await nutils.close_shared_clients()

    @pytest.mark.asyncio
    async def test_api_session_shared_and_cookie_less(self):
        """共享的是连接池不是登录态: 各接口鉴权在请求体, cookie 一律不存。"""
        session = nutils.get_api_session()
        assert nutils.get_api_session() is session
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        await session.close()


class TestStaminaBlobLoad:
    """缺陷: 每次查体力都把整份手账 JSON 从库里读出来解析一遍, 只为拿头像兜底地址。"""

    def _patch(self, monkeypatch, tmp_path: Path, user):
        loads: list = []

        async def fake_load(*a, **k):
            loads.append(a)
            return None

        async def fake_realtime(**k):
            return {"energy": 1, "estimated_energy": 2}

        monkeypatch.setattr(niki_stamina, "require_user", _async_returns(user))
        monkeypatch.setattr(niki_stamina, "fetch_realtime_stamina", fake_realtime)
        monkeypatch.setattr(niki_stamina, "load_cached_data", fake_load)
        monkeypatch.setattr(niki_stamina, "render_html_to_image", _async_returns(_png_bytes()))
        monkeypatch.setattr(niki_stamina, "USER_DATA_PATH", tmp_path)
        return loads

    def test_skips_blob_when_profile_complete(self, monkeypatch, tmp_path):
        (tmp_path / "101").mkdir()
        (tmp_path / "101" / "avatar.png").write_bytes(_png_bytes())
        user = SimpleNamespace(openid="o", uid="101", token="t", client_id=1106, nickname="妮", level=9)
        loads = self._patch(monkeypatch, tmp_path, user)
        asyncio.run(niki_stamina.niki_stamina_cmd(FakeBot(), FakeEv()))
        assert loads == []

    def test_loads_blob_when_nickname_missing(self, monkeypatch, tmp_path):
        user = SimpleNamespace(openid="o", uid="101", token="t", client_id=1106, nickname="", level=9)
        loads = self._patch(monkeypatch, tmp_path, user)
        asyncio.run(niki_stamina.niki_stamina_cmd(FakeBot(), FakeEv()))
        assert len(loads) == 1


class TestCalendarManifestCache:
    def test_manifest_fetched_once_per_ttl(self, monkeypatch):
        niki_calendar._MANIFEST_CACHE.clear()
        manifest = {"versions": [{"version": "2.7", "images": []}], "latest_version": "2.7"}
        session = FakeSession({"manifest.json": _Resp(raw=json.dumps(manifest).encode())})
        monkeypatch.setattr(niki_calendar, "get_api_session", lambda: session)
        first = asyncio.run(niki_calendar._fetch_manifest())
        second = asyncio.run(niki_calendar._fetch_manifest())
        assert first == second
        assert len(session.calls) == 1


# ---------------------------------------------------------------------------
# 8. 渲染管线
# ---------------------------------------------------------------------------


class TestRenderPipelineOffload:
    """缺陷: PIL 缩放 / PNG 编码 / 读图 + base64 同步跑在事件循环上,
    单张卡片阻塞 0.4~0.5s, 期间整个 bot 的其它命令全部卡住。"""

    def _patch(self, monkeypatch, seen: dict):
        async def fake_render(html, **kwargs):
            return _png_bytes()

        monkeypatch.setattr(ri, "render_html_to_bytes", fake_render)
        orig_load, orig_down = ri._load_data_uris, ri._downscale_png

        def spy_load(paths):
            seen["load"] = threading.current_thread()
            return orig_load(paths)

        def spy_down(image_bytes, target_w):
            seen["down"] = threading.current_thread()
            return orig_down(image_bytes, target_w)

        monkeypatch.setattr(ri, "_load_data_uris", spy_load)
        monkeypatch.setattr(ri, "_downscale_png", spy_down)

    def test_blocking_steps_run_off_event_loop(self, monkeypatch):
        seen: dict = {}
        self._patch(monkeypatch, seen)
        html = '<html><body><img src="images/icon/五星.webp"><p>无限暖暖</p></body></html>'
        out = asyncio.run(ri.render_html_to_image(html, max_width=64))
        assert out
        assert seen["load"] is not threading.main_thread()
        assert seen["down"] is not threading.main_thread()

    def test_same_file_read_once_per_render(self, monkeypatch, tmp_path):
        real_read = Path.read_bytes
        counter = {"n": 0}

        def counting(self):
            counter["n"] += 1
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", counting)
        icon = tmp_path / "star.webp"
        icon.write_bytes(_png_bytes((8, 8)))
        url = f"file:///{str(icon).replace(chr(92), '/')}"
        html = "".join(f'<img src="{url}">' for _ in range(6))
        out = asyncio.run(ri._inline_local_images(html))
        assert out.count("data:image/") == 6
        assert counter["n"] == 1

    def test_missing_file_left_untouched(self):
        html = '<img src="file:///Z:/definitely/missing.png">'
        assert asyncio.run(ri._inline_local_images(html)) == html


def test_wardrobe_context_no_dead_clothes_json():
    """clothes_json(整页 JSON 副本)没有任何模板读取, 白白多序列化 190KB。"""
    note = {"info_from_self": {"gacha_list": _gacha(), "suit_list": ["10529"]}}
    draw_map = dns.parse_note_book_info_with_suit_list(note, [_suit()])
    suits = dns.merge_draw_info_to_suit_card_list([_suit()], draw_map)
    ctx = build_wardrobe_context({"state": {"suitCardListData": suits}}, "limited_8", None, None, "all", 1, 99)
    assert "clothes_json" not in ctx
    assert ctx["clothes"]


def test_every_registered_trigger_points_at_a_real_handler():
    """守卫「辅助函数插到装饰器下面」这类事故: 当时 _parse_page 被注册成了命令处理器,
    真正的 niki_blessing_cmd 反而没注册 —— 导入期 smoke 发现不了。"""
    import inspect
    import importlib

    for mod in (
        "niki_blessing",
        "niki_card",
        "niki_calendar",
        "niki_gacha_page.page_router",
        "niki_help",
        "niki_login",
        "niki_refresh",
        "niki_resources",
        "niki_stamina",
    ):
        importlib.import_module(f"gsuid_core.plugins.NIKIUID.NIKIUID.{mod}")

    checked = []
    for sv_name, sv in SL.lst.items():
        if not sv_name.startswith("niki"):
            continue
        for by_type in sv.TL.values():
            for trig in by_type.values():
                handler = inspect.unwrap(trig.func)
                checked.append((sv_name, trig.keyword))
                assert asyncio.iscoroutinefunction(handler), (sv_name, trig.keyword, handler)
                assert handler.__module__.startswith("gsuid_core.plugins.NIKIUID.NIKIUID"), handler
    assert len(checked) >= 40, checked
    assert any(name == "niki祝福闪光" for name, _ in checked)


def test_safe_fname_rejects_control_chars():
    assert page_router._safe_fname("abc_160.webp")
    assert not page_router._safe_fname("a\x00.png")
    assert not page_router._safe_fname("a\nb.png")
    assert not page_router._safe_fname("C:x.png")


@pytest.mark.asyncio
async def test_stamina_zero_timestamp_has_zero_age(monkeypatch):
    """缺陷: timestamp 缺失时 (now - 0)/3600 把「数据年龄」算成几十万小时。"""
    routes = {
        "start_sync": _Resp(json_data={"code": 0}),
        "note/book/info": _Resp(raw=json.dumps({"code": 0, "info_from_gm": {"energy": 10}}).encode()),
    }
    monkeypatch.setattr(stamina_service, "get_api_session", lambda: FakeSession(routes))
    monkeypatch.setattr(stamina_service, "decompress_snappy_payload", _echo_decompress)
    result = await stamina_service.fetch_realtime_stamina("t", "o")
    assert result["data_age_hours"] == 0.0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _async_returns(value):
    """返回一个恒定产出 value 的 async 函数(monkeypatch 用)。"""

    async def _fn(*args, **kwargs):
        return value

    return _fn
