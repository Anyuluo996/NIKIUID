"""共鸣卡池日程回归测试。

数据形态取自 2026-11-28 的 suit/list 真实返回(每套装自带卡池起止毫秒时间戳),
网络一律打桩, 不出网。
"""

import json
from datetime import datetime

import pytest

from gsuid_core.sv import SL
from gsuid_core.models import Event
from gsuid_core.plugins.NIKIUID.NIKIUID import niki_pool
from gsuid_core.plugins.NIKIUID.NIKIUID.utils import render_pool_card
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services import pool_service

TZ = pool_service.TZ_SHANGHAI


def _sec(text: str) -> int:
    """北京时间 "YYYY-mm-dd HH:MM:SS" → 秒级时间戳。"""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp())


def _ms(text: str) -> int:
    return _sec(text) * 1000


# 2026-11-29 12:00 北京时间: 3.0 首日卡池进行中
NOW = _sec("2026-11-29 12:00:00")


def _suit(
    suit_id,
    pool_id,
    pool_name,
    level,
    name,
    start="2026-11-27 04:15:00",
    end="2027-01-06 03:49:59",
    limit_type="固定时间开启",
    with_ts=True,
):
    suit = {
        "suit_id": suit_id,
        "card_pool_id": pool_id,
        "name": [{"lang": "zh-cn", "text": name}],
        "level": level,
        "preview_image": f"https://webstatic.papegames.com/x/{suit_id}.png",
        "card_time_limit_type": limit_type,
        "card_start_time": start,
        "card_end_time": end,
    }
    if pool_name is not None:
        suit["card_pool_name"] = [{"lang": "zh-cn", "text": pool_name}]
    suit["card_start_timestamp"] = _ms(start) if with_ts else 0
    suit["card_end_timestamp"] = _ms(end) if with_ts else 0
    return suit


def _suit_list() -> list[dict]:
    return [
        # 常驻: 结束时间是 9999 哨兵值
        _suit("10056", "1", "遥远之海", 4, "潮汐鲨影", "2024-11-15 20:49:39", "9999-01-01 00:00:00", "默认开启"),
        _suit("10033", "1", "遥远之海", 5, "天鹅童话", "2024-11-15 20:49:39", "9999-01-01 00:00:00", "默认开启"),
        # 进行中
        _suit("10210", "83", "谁将群星归还尘世", 4, "自深寂中"),
        _suit("10529", "83", "谁将群星归还尘世", 8, "于此重见繁星"),
        _suit("10457", "84", "谁曾叩响她的清晨", 4, "向不朽者献弈"),
        _suit("10526", "84", "谁曾叩响她的清晨", 5, "若见沐光之窗"),
        # 复刻: 更早结束
        _suit("10049", "40", "菇灯萤梦", 4, "森息浮光", end="2026-12-16 09:59:59"),
        # 已结束
        _suit("10350", "42", "何人消隐于祷声", 5, "隐于祷音", "2026-11-13 10:15:00", "2026-11-27 01:29:59"),
        _suit("10438", "80", "雪落颂愿时", 5, "绽若颂愿心", "2026-10-30 05:00:00", "2026-11-27 01:29:59"),
        # 尚未开启
        _suit("10600", "90", "未来之池", 5, "明日的约定", "2026-12-20 04:15:00", "2027-01-05 03:49:59"),
    ]


@pytest.fixture(autouse=True)
def _reset_pool_cache():
    """进程内缓存是模块级状态, 用例之间不能互相命中。"""
    pool_service.reset_cache()
    yield
    pool_service.reset_cache()


def _ids(pools) -> list[str]:
    return [p["pool_id"] for p in pools]


class TestBuildPools:
    def test_groups_suits_by_pool(self):
        pools, skipped = pool_service.build_pools(_suit_list())
        assert skipped == 0
        by_id = {p["pool_id"]: p for p in pools}
        assert sorted(by_id) == ["1", "40", "42", "80", "83", "84", "90"]
        assert [s["suit_id"] for s in by_id["83"]["suits"]] == ["10529", "10210"]
        assert [s["level_label"] for s in by_id["83"]["suits"]] == ["星冕", "四星"]

    def test_suits_sorted_by_level_desc(self):
        pools, _ = pool_service.build_pools(_suit_list())
        by_id = {p["pool_id"]: p for p in pools}
        # 输入顺序是 四星在前, 五星在后; 聚合后必须 星冕/五星 在前
        assert [s["level"] for s in by_id["84"]["suits"]] == [5, 4]
        assert [s["level"] for s in by_id["1"]["suits"]] == [5, 4]

    def test_millisecond_timestamps_become_seconds(self):
        pools, _ = pool_service.build_pools(_suit_list())
        pool = next(p for p in pools if p["pool_id"] == "83")
        assert pool["start_ts"] == _sec("2026-11-27 04:15:00")
        assert pool["end_ts"] == _sec("2027-01-06 03:49:59")

    def test_permanent_by_sentinel_end(self):
        pools, _ = pool_service.build_pools(_suit_list())
        pool = next(p for p in pools if p["pool_id"] == "1")
        assert pool["permanent"] is True
        # 常驻没有结束时间可言, 统一归 0
        assert pool["end_ts"] == 0

    def test_permanent_by_type_when_end_missing(self):
        suit = _suit("10033", "1", "遥远之海", 5, "天鹅童话", "2024-11-15 20:49:39", "", "默认开启", with_ts=False)
        pools, skipped = pool_service.build_pools([suit])
        assert skipped == 0
        assert pools[0]["permanent"] is True

    def test_fixed_pool_without_end_is_skipped(self):
        suit = _suit("10529", "83", "谁将群星归还尘世", 8, "于此重见繁星", with_ts=False)
        suit["card_end_time"] = ""
        pools, skipped = pool_service.build_pools([suit])
        assert pools == []
        assert skipped == 1

    def test_string_time_fallback(self):
        """毫秒时间戳缺失时退回解析 "YYYY-mm-dd HH:MM:SS" 字符串, 结果必须一致。"""
        pools, _ = pool_service.build_pools(_suit_list())
        stripped = [{**suit, "card_start_timestamp": 0, "card_end_timestamp": 0} for suit in _suit_list()]
        pools2, skipped = pool_service.build_pools(stripped)
        assert skipped == 0
        assert [(p["pool_id"], p["start_ts"], p["end_ts"]) for p in pools] == [
            (p["pool_id"], p["start_ts"], p["end_ts"]) for p in pools2
        ]

    def test_pool_name_fallback_to_suit_name(self):
        pools, _ = pool_service.build_pools([_suit("10529", "83", None, 8, "于此重见繁星")])
        assert pools[0]["name"] == "于此重见繁星"

    def test_pool_name_double_encoded_json(self):
        suit = _suit("10529", "83", None, 8, "于此重见繁星")
        suit["card_pool_name"] = '[{"lang": "zh-cn", "text": "谁将群星归还尘世"}]'
        pools, _ = pool_service.build_pools([suit])
        assert pools[0]["name"] == "谁将群星归还尘世"

    def test_non_dict_entries_ignored(self):
        pools, skipped = pool_service.build_pools(["bad", None, *_suit_list()])
        assert skipped == 0
        assert len(pools) == 7

    def test_empty_input(self):
        assert pool_service.build_pools(None) == ([], 0)
        assert pool_service.build_pools([]) == ([], 0)


class TestClassifyPools:
    def test_open_upcoming_ended_permanent_at_now(self):
        schedule = pool_service.build_schedule(_suit_list(), NOW)
        # 进行中按结束时间升序: 复刻(12-16 结束)在前, 同时刻结束的按卡池 ID
        assert _ids(schedule["open"]) == ["40", "83", "84"]
        assert _ids(schedule["upcoming"]) == ["90"]
        # 已结束按结束时间降序
        assert _ids(schedule["ended"]) == ["42", "80"]
        assert _ids(schedule["permanent"]) == ["1"]

    def test_pool_leaves_open_once_ended(self):
        end_ts = _sec("2027-01-06 03:49:59")
        at_end = pool_service.classify_pools(pool_service.build_pools(_suit_list())[0], end_ts)
        assert _ids(at_end["open"]) == []
        assert _ids(at_end["ended"])[:2] == ["83", "84"]

    def test_pool_is_upcoming_before_start(self):
        # 一周前(11-22): 3.0 首日卡池还没开, 上个版本的两个池子在进行中
        before = pool_service.classify_pools(pool_service.build_pools(_suit_list())[0], NOW - 7 * 86400)
        assert _ids(before["open"]) == ["42", "80"]
        assert _ids(before["upcoming"]) == ["40", "83", "84", "90"]

    def test_start_boundary_is_open(self):
        start_ts = _sec("2026-11-27 04:15:00")
        at_start = pool_service.classify_pools(pool_service.build_pools(_suit_list())[0], start_ts)
        assert "83" in _ids(at_start["open"])


class TestFormatting:
    def test_countdown_days_with_hours(self):
        target = NOW + 37 * 86400 + 19 * 3600
        assert pool_service.format_countdown(target, NOW) == "37天19小时"

    def test_countdown_trims_zero_lower_unit(self):
        assert pool_service.format_countdown(NOW + 38 * 86400, NOW) == "38天"
        assert pool_service.format_countdown(NOW + 5 * 3600, NOW) == "5小时"

    def test_countdown_hours_minutes_and_minutes_only(self):
        assert pool_service.format_countdown(NOW + 5 * 3600 + 20 * 60, NOW) == "5小时20分"
        assert pool_service.format_countdown(NOW + 12 * 60 + 30, NOW) == "12分钟"

    def test_countdown_past_is_empty(self):
        assert pool_service.format_countdown(NOW, NOW) == ""
        assert pool_service.format_countdown(NOW - 1, NOW) == ""

    def test_time_is_shanghai(self):
        assert pool_service.format_time(_sec("2026-11-27 04:15:00")) == "2026-11-27 04:15"
        assert pool_service.format_date(_sec("2026-11-27 04:15:00")) == "2026-11-27"

    def test_level_label(self):
        assert pool_service.level_label(8) == "星冕"
        assert pool_service.level_label(5) == "五星"
        assert pool_service.level_label(4) == "四星"
        assert pool_service.level_label(3) == "3星"

    def test_schedule_text(self):
        schedule = pool_service.build_schedule(_suit_list(), NOW)
        text = pool_service.format_schedule_text(schedule, NOW, recent=2)
        assert "【进行中】" in text
        assert "◆ 菇灯萤梦: 四星 森息浮光" in text
        assert "◆ 谁将群星归还尘世: 星冕 于此重见繁星 · 四星 自深寂中" in text
        assert "2026-11-27 04:15 ~ 2027-01-06 03:49" in text
        assert "【即将开启】" in text
        assert "◇ 未来之池: 五星 明日的约定" in text
        assert "【常驻】" in text
        assert "○ 遥远之海: 五星 天鹅童话 · 四星 潮汐鲨影" in text
        assert "【最近结束】" in text
        assert "· 何人消隐于祷声: 五星 隐于祷音 (2026-11-27 结束)" in text
        assert "· 雪落颂愿时: 五星 绽若颂愿心 (2026-11-27 结束)" in text

    def test_schedule_text_recent_limit(self):
        schedule = pool_service.build_schedule(_suit_list(), NOW)
        # recent=1: 已结束有两期, 只列最近的一期
        text = pool_service.format_schedule_text(schedule, NOW, recent=1)
        assert "何人消隐于祷声" in text
        assert "雪落颂愿时" not in text
        # recent=0: 不出「最近结束」区块
        assert "【最近结束】" not in pool_service.format_schedule_text(schedule, NOW, recent=0)

    def test_schedule_text_marks_stale_cache(self):
        schedule = {**pool_service.build_schedule(_suit_list(), NOW), "fetched_at": NOW - 3600, "stale": True}
        text = pool_service.format_schedule_text(schedule, NOW)
        assert "可能过期" in text

    def test_schedule_text_without_open_pools(self):
        schedule = pool_service.build_schedule(_suit_list(), NOW + 60 * 86400)
        text = pool_service.format_schedule_text(schedule, NOW + 60 * 86400)
        assert "当前没有开放的限定卡池" in text

    def test_history_text(self):
        schedule = pool_service.build_schedule(_suit_list(), NOW)
        text = pool_service.format_history_text(schedule, count=1)
        assert "共 2 期, 显示最近 1 期" in text
        assert text.startswith("【最近结束的卡池】")
        assert "何人消隐于祷声" in text
        assert "雪落颂愿时" not in text

    def test_history_text_empty(self):
        assert pool_service.format_history_text({"ended": []}) == "暂无已结束的卡池记录"


class TestGetPoolSchedule:
    @pytest.mark.asyncio
    async def test_fetches_once_then_serves_from_cache(self, monkeypatch):
        calls = 0

        async def fake_fetch():
            nonlocal calls
            calls += 1
            return _suit_list()

        monkeypatch.setattr(pool_service, "_fetch_suit_list", fake_fetch)
        first = await pool_service.get_pool_schedule(now=NOW)
        second = await pool_service.get_pool_schedule(now=NOW + 60)
        assert calls == 1
        assert _ids(first["open"]) == _ids(second["open"]) == ["40", "83", "84"]
        assert first["stale"] is False
        assert first["fetched_at"] > 0

    @pytest.mark.asyncio
    async def test_cached_pools_are_reclassified_by_call_time(self, monkeypatch):
        """缓存的是全量卡池: 缓存期内卡池到期, 再查必须显示成已结束。"""

        async def fake_fetch():
            return _suit_list()

        monkeypatch.setattr(pool_service, "_fetch_suit_list", fake_fetch)
        await pool_service.get_pool_schedule(now=NOW)
        later = await pool_service.get_pool_schedule(now=_sec("2027-01-06 03:49:59"))
        assert _ids(later["open"]) == []
        assert _ids(later["ended"])[:2] == ["83", "84"]

    @pytest.mark.asyncio
    async def test_fetch_failure_without_cache_returns_none(self, monkeypatch):
        async def fake_fetch():
            return None

        monkeypatch.setattr(pool_service, "_fetch_suit_list", fake_fetch)
        assert await pool_service.get_pool_schedule(now=NOW) is None

    @pytest.mark.asyncio
    async def test_fetch_failure_falls_back_to_stale_cache(self, monkeypatch):
        results = iter([_suit_list(), None])

        async def fake_fetch():
            return next(results)

        monkeypatch.setattr(pool_service, "_fetch_suit_list", fake_fetch)
        good = await pool_service.get_pool_schedule(now=NOW)
        # 让缓存过期, 强制下一次重新拉取(这次失败)
        monkeypatch.setattr(pool_service, "_cache_monotonic", -(10**9))
        stale = await pool_service.get_pool_schedule(now=NOW)
        assert good["stale"] is False
        assert stale["stale"] is True
        assert _ids(stale["open"]) == ["40", "83", "84"]
        assert stale["fetched_at"] == good["fetched_at"]


class _FakeResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.requests = []

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.response


class TestFetchSuitList:
    @pytest.mark.asyncio
    async def test_public_request_has_no_credentials(self, monkeypatch):
        """免登录: 请求体只带 client_id + 签名, 不能带 token / openid。"""
        payload = {"code": 0, "data": {"list": _suit_list()}}
        session = _FakeSession(_FakeResponse(200, json.dumps(payload).encode()))
        monkeypatch.setattr(pool_service, "get_api_session", lambda: session)

        suits = await pool_service._fetch_suit_list()
        assert len(suits) == 10
        url, kwargs = session.requests[0]
        assert url.endswith("/v1/strategy/main/suit/list")
        body = kwargs["json"]
        assert set(body) == {"client_id", "timestamp", "sign"}
        assert body["client_id"] == 1106
        assert len(body["sign"]) == 32

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            _FakeResponse(502, b"bad gateway"),
            _FakeResponse(200, b"not json"),
            _FakeResponse(200, b'{"code": 401, "info": "unauthorized"}'),
        ],
    )
    async def test_failure_returns_none(self, monkeypatch, response):
        monkeypatch.setattr(pool_service, "get_api_session", lambda: _FakeSession(response))
        assert await pool_service._fetch_suit_list() is None

    @pytest.mark.asyncio
    async def test_code_absent_is_accepted(self, monkeypatch):
        """snappy 端点的成功口径是 code 为 0 或没有该字段, 这里保持一致。"""
        session = _FakeSession(_FakeResponse(200, b'{"data": {"list": [{"suit_id": "1"}]}}'))
        monkeypatch.setattr(pool_service, "get_api_session", lambda: session)
        assert await pool_service._fetch_suit_list() == [{"suit_id": "1"}]

    @pytest.mark.asyncio
    async def test_network_error_returns_none(self, monkeypatch):
        import aiohttp

        class _Boom:
            def post(self, url, **kwargs):
                raise aiohttp.ClientConnectionError("boom")

        monkeypatch.setattr(pool_service, "get_api_session", lambda: _Boom())
        assert await pool_service._fetch_suit_list() is None


class TestRenderPoolCard:
    @pytest.mark.asyncio
    async def test_template_gets_open_pools_and_local_previews(self, monkeypatch):
        captured = {}

        async def fake_localize(urls):
            return {url: f"file:/// thumbs/{url.rsplit('/', 1)[-1]}" for url in urls}

        async def fake_render(html):
            captured["html"] = html
            return b"png-bytes"

        monkeypatch.setattr(render_pool_card, "localize_suit_previews", fake_localize)
        monkeypatch.setattr(render_pool_card, "niki_prefix", lambda: "nk")

        schedule = pool_service.build_schedule(_suit_list(), NOW)
        schedule.update(fetched_at=NOW, stale=False)
        image = await render_pool_card.render_pool_card(schedule, render_fn=fake_render, now=NOW)
        assert image == b"png-bytes"

        html = captured["html"]
        assert "共鸣卡池日程" in html
        assert "谁将群星归还尘世" in html
        assert "于此重见繁星" in html
        assert "file:/// thumbs/10529.png" in html
        assert "后结束" in html
        assert 'class="tag tag-8"' in html
        assert "nk卡池 往期" in html
        # 已结束/常驻不下预览图
        assert "thumbs/10350.png" not in html

    @pytest.mark.asyncio
    async def test_urgent_countdown_and_stale_tip(self, monkeypatch):
        captured = {}

        async def fake_localize(urls):
            return {}

        async def fake_render(html):
            captured["html"] = html
            return b"png"

        monkeypatch.setattr(render_pool_card, "localize_suit_previews", fake_localize)
        monkeypatch.setattr(render_pool_card, "niki_prefix", lambda: "nk")

        # 距 83 号池结束还差 2 小时 → 标红; 数据来自过期缓存 → 提示
        now = _sec("2027-01-06 01:49:59")
        schedule = pool_service.build_schedule(_suit_list(), now)
        schedule.update(fetched_at=now, stale=True)
        await render_pool_card.render_pool_card(schedule, render_fn=fake_render, now=now)
        html = captured["html"]
        assert "countdown urgent" in html
        assert "可能已过期" in html

    @pytest.mark.asyncio
    async def test_no_open_pools_shows_empty_tip(self, monkeypatch):
        captured = {}

        async def fake_localize(urls):
            return {}

        async def fake_render(html):
            captured["html"] = html
            return b"png"

        monkeypatch.setattr(render_pool_card, "localize_suit_previews", fake_localize)
        monkeypatch.setattr(render_pool_card, "niki_prefix", lambda: "nk")

        schedule = pool_service.build_schedule(_suit_list(), NOW + 60 * 86400)
        schedule.update(fetched_at=NOW, stale=False)
        await render_pool_card.render_pool_card(schedule, render_fn=fake_render, now=NOW + 60 * 86400)
        assert "当前没有开放的限定卡池" in captured["html"]

    @pytest.mark.asyncio
    async def test_render_error_returns_none(self, monkeypatch):
        async def fake_localize(urls):
            raise RuntimeError("download failed")

        monkeypatch.setattr(render_pool_card, "localize_suit_previews", fake_localize)
        monkeypatch.setattr(render_pool_card, "niki_prefix", lambda: "nk")
        schedule = pool_service.build_schedule(_suit_list(), NOW)
        assert await render_pool_card.render_pool_card(schedule, render_fn=None, now=NOW) is None


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send(self, message, **kwargs):
        self.sent.append(message)


def _event(text: str = "") -> Event:
    """宿主解析完命令后的 Event: raw_text 是原文, text 是去掉命令词的参数。"""
    return Event(raw_text="nk卡池" + (f" {text}" if text else ""), text=text)


def _fake_schedule_cls():
    return {**pool_service.build_schedule(_suit_list(), NOW), "fetched_at": NOW, "stale": False}


async def _fake_schedule(now=None):
    return _fake_schedule_cls()


class TestPoolCommand:
    @pytest.mark.asyncio
    async def test_default_sends_image(self, monkeypatch):
        async def fake_render(schedule, render_fn=None, now=None):
            assert _ids(schedule["open"]) == ["40", "83", "84"]
            return b"png"

        monkeypatch.setattr(niki_pool, "get_pool_schedule", _fake_schedule)
        monkeypatch.setattr(niki_pool, "render_pool_card", fake_render)
        bot = _FakeBot()
        await niki_pool.niki_pool_cmd(bot, _event())
        assert len(bot.sent) == 1
        assert bot.sent[0].type == "image"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arg", ["往期", "历史", "结束", "列表", "History", "LS", " 往期 "])
    async def test_history_arg_sends_text_list_without_rendering(self, monkeypatch, arg):
        async def unexpected_render(*args, **kwargs):
            raise AssertionError("history view must not render")

        monkeypatch.setattr(niki_pool, "get_pool_schedule", _fake_schedule)
        monkeypatch.setattr(niki_pool, "render_pool_card", unexpected_render)
        bot = _FakeBot()
        await niki_pool.niki_pool_cmd(bot, _event(arg))
        assert len(bot.sent) == 1
        assert isinstance(bot.sent[0], str)
        assert "【最近结束的卡池】" in bot.sent[0]
        assert "何人消隐于祷声" in bot.sent[0]

    @pytest.mark.asyncio
    async def test_unknown_arg_still_renders_card(self, monkeypatch):
        calls = []

        async def fake_render(schedule, render_fn=None, now=None):
            calls.append(schedule)
            return b"png"

        monkeypatch.setattr(niki_pool, "get_pool_schedule", _fake_schedule)
        monkeypatch.setattr(niki_pool, "render_pool_card", fake_render)
        bot = _FakeBot()
        await niki_pool.niki_pool_cmd(bot, _event("随便"))
        assert len(calls) == 1
        assert len(bot.sent) == 1
        assert bot.sent[0].type == "image"

    @pytest.mark.asyncio
    async def test_render_failure_falls_back_to_text(self, monkeypatch):
        async def fake_render(schedule, render_fn=None, now=None):
            return None

        monkeypatch.setattr(niki_pool, "get_pool_schedule", _fake_schedule)
        monkeypatch.setattr(niki_pool, "render_pool_card", fake_render)
        bot = _FakeBot()
        await niki_pool.niki_pool_cmd(bot, _event())
        assert len(bot.sent) == 1
        assert "◆ 谁将群星归还尘世" in bot.sent[0]

    @pytest.mark.asyncio
    async def test_fetch_failure_notifies(self, monkeypatch):
        async def none_schedule(now=None):
            return None

        monkeypatch.setattr(niki_pool, "get_pool_schedule", none_schedule)
        bot = _FakeBot()
        await niki_pool.niki_pool_cmd(bot, _event())
        assert bot.sent == ["卡池数据获取失败, 请稍后再试"]


def _host_dispatch_order(raw: str) -> list:
    """宿主真正会依次执行的触发器: 同优先级先比类型(fullmatch 先于 command), 同类型命令字长的先。"""
    from gsuid_core.trigger import dispatch_sort_key

    matches = []
    for trig_type, triggers in SL.lst["niki卡池"].TL.items():
        if trig_type not in ("fullmatch", "command"):
            continue
        for trig in triggers.values():
            if trig.check_command(Event(raw_text=raw)):
                matches.append((dispatch_sort_key(trig, 0), trig))
    return [trig for _key, trig in sorted(matches, key=lambda item: item[0])]


class TestHostTrigger:
    """走宿主真实 Trigger: nk卡池 / nk卡池 往期 都要能触发, 且 ev.text 是去命令后的参数。

    宿主只执行排序后第一个命中的触发器(block=True), 所以这里也只断言第一个。
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw,expected_text",
        [
            ("nk卡池", ""),
            ("nk卡池 往期", "往期"),
            # 命令字长的优先: 「卡池日程」先于「卡池」命中, 参数才不会带上"日程"
            ("niki卡池日程 历史", "历史"),
            ("nk共鸣卡池", ""),
            ("nkkl", ""),
            ("nk卡池往期", "往期"),
        ],
    )
    async def test_first_dispatched_trigger_exposes_args(self, raw, expected_text):
        order = _host_dispatch_order(raw)
        assert order, f"real host trigger did not match {raw!r}"
        ev = await order[0].get_command(Event(raw_text=raw))
        assert (ev.text or "").strip() == expected_text

    @pytest.mark.asyncio
    async def test_bare_command_runs_fullmatch_first(self):
        order = _host_dispatch_order("nk卡池")
        assert order[0].type == "fullmatch"

    @pytest.mark.parametrize("raw", ["nk抽卡", "卡池", "nk卡", "nkl"])
    def test_unrelated_text_does_not_match(self, raw):
        assert _host_dispatch_order(raw) == []
