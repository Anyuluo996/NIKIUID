"""探索统计测试: 纯函数聚合 / 编排与缓存 / 文案 / 命令与宿主触发。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gsuid_core.sv import SL
from gsuid_core.models import Event
from gsuid_core.plugins.NIKIUID.NIKIUID import niki_explore
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services import explore_stats_service as ess


def _static():
    return {
        "stages": {
            "S1": [{"id": 900, "catalog": 13}, {"id": 901, "catalog": 20}],
            "S2": [{"id": 910, "catalog": 11}],
            # 模板 catalog 不在统计清单里(如采集物入口), 标记仍要并入
            "S3": [{"id": 920, "catalog": 12}],
        },
        "stage_tags": {
            "1": {
                "S1": {"tag": "A"},
                "S2": {"tag": "B"},
                "S3": {"tag": "A"},
            },
            "1010202": {},
        },
        "partitions": {"心愿原野": {"A"}, "伊赞之土": {"B"}},
        "spawners": {
            "1": [
                {"id": 1, "catalog": 11, "tag": "A", "stage_id": ""},
                {"id": 2, "catalog": 11, "tag": "A", "stage_id": ""},
                {"id": 3, "catalog": 12, "tag": "B", "stage_id": ""},
                {"id": 4, "catalog": 13, "tag": "A", "stage_id": "S1"},
                {"id": 5, "catalog": 99, "tag": "A", "stage_id": ""},
                {"id": 6, "catalog": 11, "tag": "ZZ", "stage_id": ""},
                {"id": 7, "catalog": 20, "tag": "A", "stage_id": "S2"},
                {"id": 99, "catalog": 300, "tag": "A", "stage_id": "S3"},
            ],
            "1010202": [{"id": 8, "catalog": 13, "tag": "", "stage_id": ""}],
        },
    }


def _user_info():
    return {
        "star": [1],
        "dewdrop": [3],
        "pillar": [],
        "box": [900],
        "read": [],
        "cruise": [],
    }


def _region(stats, name):
    return next(r for r in stats["regions"] if r["name"] == name)


def _item(region, catalog_id):
    return next(i for i in region["items"] if i["catalog"] == catalog_id)


class TestBuildExploreStats:
    def test_region_counts_and_union_matching(self):
        stats = ess.build_explore_stats(_static(), _user_info())

        xy = _region(stats, "心愿原野")
        assert _item(xy, 11) == {"catalog": 11, "name": "奇想星", "collected": 1, "total": 2}
        # spawner 1 条 + S1 室内标记 1 条, 其中标记 900 在 box 里
        assert _item(xy, 13)["total"] == 2
        assert _item(xy, 13)["collected"] == 1
        # spawner 1 条 + S2 室内标记 1 条
        assert _item(xy, 20)["total"] == 2

        yz = _region(stats, "伊赞之土")
        assert _item(yz, 12)["collected"] == 1
        # S3 模板(tag=A)不在伊赞, 它的标记归心愿原野
        assert _item(xy, 12)["total"] == 1

    def test_stage_template_outside_catalog_still_merges(self):
        """回归: 模板 catalog 不在统计清单时, 标记不能丢。"""
        stats = ess.build_explore_stats(_static(), _user_info())
        xy = _region(stats, "心愿原野")
        # S3 模板是 catalog 300, 标记 920(catalog 12) 继承它的 tag=A
        assert _item(xy, 12)["total"] == 1

    def test_unknown_partition_tag_dropped(self):
        stats = ess.build_explore_stats(_static(), _user_info())
        # id 6 的 tag=ZZ 不在任何分区, 不该计进任何区域
        all_stars = sum(i["total"] for r in stats["regions"] for i in r["items"] if i["catalog"] == 11)
        assert all_stars == 3  # 心愿原野 2 + S2 标记 1

    def test_world_without_partition_plan_merged(self):
        stats = ess.build_explore_stats(_static(), _user_info())
        wn = _region(stats, "蜗牛城")
        assert _item(wn, 13)["total"] == 1

    def test_region_order_follows_plan(self):
        stats = ess.build_explore_stats(_static(), _user_info())
        names = [r["name"] for r in stats["regions"]]
        assert names == [n for n, _ in ess.REGION_PLAN if n in names]
        xy = _region(stats, "心愿原野")
        catalogs = [i["catalog"] for i in xy["items"]]
        plan = [c for c in dict(ess.REGION_PLAN)["心愿原野"] if c in catalogs]
        assert catalogs == plan

    def test_collect_is_lower_bound_not_over_counted(self):
        # box 里的 900 已收集, spawner 里的 4 未收集
        stats = ess.build_explore_stats(_static(), _user_info())
        assert _item(_region(stats, "心愿原野"), 13)["collected"] == 1

    def test_xixiya_row_split_star_dew(self):
        stats = ess.build_explore_stats(
            _static(),
            _user_info(),
            xixiya={"star": 52, "dew": 126},
            res_max={"xixiya_whimsystar_max": 328, "xixiya_dew_max": 1860},
        )
        xx = stats["xixiya"]
        assert (xx["collected"], xx["total"]) == (178, 2188)
        assert [(i["catalog"], i["collected"], i["total"]) for i in xx["items"]] == [
            (11, 52, 328),
            (12, 126, 1860),
        ]

    def test_xixiya_skips_items_without_official_max(self):
        stats = ess.build_explore_stats(
            _static(),
            _user_info(),
            xixiya={"star": 52, "dew": 126},
            res_max={"xixiya_whimsystar_max": 328},
        )
        assert [i["catalog"] for i in stats["xixiya"]["items"]] == [11]

    @pytest.mark.parametrize(
        "xixiya,res_max",
        [(None, None), ({"star": 1, "dew": 2}, None), (None, {"xixiya_whimsystar_max": 1})],
    )
    def test_xixiya_absent_cases(self, xixiya, res_max):
        stats = ess.build_explore_stats(_static(), _user_info(), xixiya=xixiya, res_max=res_max)
        assert stats["xixiya"] is None


def _ok_static():
    return _static()


class TestGetExploreStats:
    @pytest.fixture(autouse=True)
    def _clean_cache(self):
        ess.reset_cache()
        yield
        ess.reset_cache()

    @pytest.mark.asyncio
    async def test_orchestration_passes_user_info(self, monkeypatch):
        calls = {}

        async def fake_fetch_user(token, openid, cid):
            calls["user"] = (token, openid, cid)
            return _user_info()

        async def fake_static(cid):
            return _ok_static()

        monkeypatch.setattr(ess, "_fetch_user_info", fake_fetch_user)
        monkeypatch.setattr(ess, "_fetch_static_points", fake_static)
        stats = await ess.get_explore_stats("tk", "op", client_id=1106)
        assert calls["user"] == ("tk", "op", 1106)
        assert stats is not None and stats["regions"]

    @pytest.mark.asyncio
    async def test_injected_map_user_info_skips_request(self, monkeypatch):
        async def unexpected(*args, **kwargs):
            raise AssertionError("map_user_info 已注入, 不应再请求")

        async def fake_static(cid):
            return _ok_static()

        monkeypatch.setattr(ess, "_fetch_user_info", unexpected)
        monkeypatch.setattr(ess, "_fetch_static_points", fake_static)
        stats = await ess.get_explore_stats("tk", "op", map_user_info=_user_info())
        assert stats is not None

    @pytest.mark.asyncio
    async def test_user_info_failure_returns_none(self, monkeypatch):
        async def fail_user(token, openid, cid):
            return None

        async def fake_static(cid):
            return _ok_static()

        monkeypatch.setattr(ess, "_fetch_user_info", fail_user)
        monkeypatch.setattr(ess, "_fetch_static_points", fake_static)
        assert await ess.get_explore_stats("tk", "op") is None

    @pytest.mark.asyncio
    async def test_static_failure_returns_none(self, monkeypatch):
        async def fail_static(cid):
            return None

        monkeypatch.setattr(ess, "_fetch_static_points", fail_static)
        assert await ess.get_explore_stats("tk", "op", map_user_info=_user_info()) is None


class TestStaticCache:
    @pytest.fixture(autouse=True)
    def _clean_cache(self):
        ess.reset_cache()
        yield
        ess.reset_cache()

    @pytest.mark.asyncio
    async def test_fetches_once_within_ttl(self, monkeypatch):
        count = {"n": 0}

        async def fake_static(cid):
            count["n"] += 1
            return _ok_static()

        monkeypatch.setattr(ess, "_fetch_static_points", fake_static)
        await ess.get_static_points()
        await ess.get_static_points()
        assert count["n"] == 1

    @pytest.mark.asyncio
    async def test_failure_falls_back_to_stale_cache(self, monkeypatch):
        async def fake_static(cid):
            return _ok_static()

        async def fail_static(cid):
            return None

        monkeypatch.setattr(ess, "_fetch_static_points", fake_static)
        first = await ess.get_static_points()
        ess._static_cache = (first, -(10**9))  # 置为过期
        monkeypatch.setattr(ess, "_fetch_static_points", fail_static)
        assert await ess.get_static_points() is first


class TestFormatText:
    def test_text_contains_regions_and_counts(self):
        stats = ess.build_explore_stats(
            _static(),
            _user_info(),
            xixiya={"star": 52, "dew": 126},
            res_max={"xixiya_whimsystar_max": 328, "xixiya_dew_max": 1860},
        )
        text = ess.format_explore_stats_text(stats)
        assert text.startswith("探索统计")
        assert "心愿原野" in text
        assert "奇想星 1/2" in text
        assert "西西亚 奇想星 52/328 · 灵感露珠 126/1860" in text

    def test_empty_stats(self):
        text = ess.format_explore_stats_text({"regions": [], "xixiya": None})
        assert text == "探索统计"


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send(self, message, **kwargs):
        self.sent.append(message)


def _event(text: str = "") -> Event:
    return Event(raw_text="nk探索" + (f" {text}" if text else ""), text=text)


def _stats():
    return ess.build_explore_stats(_static(), _user_info())


class TestExploreCommand:
    @pytest.fixture
    def user(self):
        return SimpleNamespace(token="tk", openid="op", client_id=1106)

    @pytest.mark.asyncio
    async def test_default_sends_image(self, monkeypatch, user):
        async def fake_require_user(bot, ev):
            return user

        async def fake_stats(**kwargs):
            assert kwargs["xixiya"] == {"star": 52, "dew": 126}
            return _stats()

        async def fake_render(stats, render_fn=None):
            return b"png"

        async def fake_cache(*args, **kwargs):
            return {"journal_data": {"state": {"userData": {"currency_total_45": 52, "currency_total_44": 126}}}}

        monkeypatch.setattr(niki_explore, "require_user", fake_require_user)
        monkeypatch.setattr(niki_explore, "load_cached_data", fake_cache)
        monkeypatch.setattr(niki_explore, "get_explore_stats", fake_stats)
        monkeypatch.setattr(niki_explore, "render_explore_card", fake_render)
        bot = _FakeBot()
        await niki_explore.niki_explore_cmd(bot, _event())
        assert len(bot.sent) == 1
        assert bot.sent[0].type == "image"

    @pytest.mark.asyncio
    async def test_render_failure_falls_back_to_text(self, monkeypatch, user):
        async def fake_require_user(bot, ev):
            return user

        async def fake_stats(**kwargs):
            return _stats()

        async def fail_render(stats, render_fn=None):
            return None

        async def fake_cache(openid):
            return None

        monkeypatch.setattr(niki_explore, "require_user", fake_require_user)
        monkeypatch.setattr(niki_explore, "load_cached_data", fake_cache)
        monkeypatch.setattr(niki_explore, "get_explore_stats", fake_stats)
        monkeypatch.setattr(niki_explore, "render_explore_card", fail_render)
        bot = _FakeBot()
        await niki_explore.niki_explore_cmd(bot, _event())
        assert len(bot.sent) == 1
        assert isinstance(bot.sent[0], str)
        assert "探索统计" in bot.sent[0]

    @pytest.mark.asyncio
    async def test_stats_failure_notifies(self, monkeypatch, user):
        async def fake_require_user(bot, ev):
            return user

        async def fail_stats(**kwargs):
            return None

        notified = []

        async def fake_notify(bot, ev, msg):
            notified.append(msg)

        async def fake_cache(openid):
            return None

        monkeypatch.setattr(niki_explore, "require_user", fake_require_user)
        monkeypatch.setattr(niki_explore, "load_cached_data", fake_cache)
        monkeypatch.setattr(niki_explore, "get_explore_stats", fail_stats)
        monkeypatch.setattr(niki_explore, "send_niki_notify", fake_notify)
        bot = _FakeBot()
        await niki_explore.niki_explore_cmd(bot, _event())
        assert bot.sent == []
        assert notified == ["探索数据获取失败, 请稍后再试"]

    @pytest.mark.asyncio
    async def test_not_logged_in_sends_nothing(self, monkeypatch):
        async def none_user(bot, ev):
            return None

        monkeypatch.setattr(niki_explore, "require_user", none_user)
        bot = _FakeBot()
        await niki_explore.niki_explore_cmd(bot, _event())
        assert bot.sent == []

    @pytest.mark.asyncio
    async def test_xixiya_cache_extraction(self, monkeypatch):
        async def fake_cache(*args, **kwargs):
            return {"journal_data": {"state": {"userData": {"currency_total_45": 52, "currency_total_44": 126}}}}

        monkeypatch.setattr(niki_explore, "load_cached_data", fake_cache)
        assert await niki_explore._xixiya_from_cache("op") == {"star": 52, "dew": 126}

    @pytest.mark.asyncio
    async def test_xixiya_cache_missing_returns_none(self, monkeypatch):
        async def fake_cache(*args, **kwargs):
            return None

        monkeypatch.setattr(niki_explore, "load_cached_data", fake_cache)
        assert await niki_explore._xixiya_from_cache("op") is None


def _host_dispatch_order(raw: str) -> list:
    from gsuid_core.trigger import dispatch_sort_key

    matches = []
    for trig_type, triggers in SL.lst["niki探索"].TL.items():
        if trig_type not in ("fullmatch", "command"):
            continue
        for trig in triggers.values():
            if trig.check_command(Event(raw_text=raw)):
                matches.append((dispatch_sort_key(trig, 0), trig))
    return [trig for _key, trig in sorted(matches, key=lambda item: item[0])]


class TestHostTrigger:
    """宿主真实 Trigger: nk探索 / nkts 都要命中, ev.text 是去命令后的参数。"""

    @pytest.mark.parametrize(
        "raw,expected_text",
        # 插件 force_prefix=niki/nk, 裸「探索」不会触发
        [("nk探索", ""), ("niki探索", ""), ("nkts", ""), ("nk探索 随便", "随便"), ("nk探索统计", "统计")],
    )
    @pytest.mark.asyncio
    async def test_dispatch(self, raw, expected_text):
        order = _host_dispatch_order(raw)
        assert order, f"{raw} 未命中任何触发器"
        ev = await order[0].get_command(Event(raw_text=raw))
        assert (ev.text or "").strip() == expected_text

    @pytest.mark.parametrize("raw", ["nk体力", "探索统计", "nkstamina", "nk日历", "nkt", "nktl"])
    def test_unrelated_text_does_not_match(self, raw):
        assert _host_dispatch_order(raw) == []


class TestParseDirConfig:
    def test_encoded_json_and_plain_list_tags(self):
        data = {
            "dir_config": [
                {"id": 1, "world_id": 1, "tags": '"[\\"A\\", \\"B\\"]"'},
                {"id": 2, "world_id": 1, "tags": ["C"]},
                # 非 world 1 / 未知分区 id, 忽略
                {"id": 2, "world_id": 2, "tags": ["X"]},
                {"id": 9, "world_id": 1, "tags": ["Y"]},
            ]
        }
        assert ess._parse_dir_config(data) == {"心愿原野": {"A", "B"}, "伊赞之土": {"C"}}

    def test_comma_separated_string_tags(self):
        out = ess._parse_dir_config({"dir_config": [{"id": 1, "world_id": 1, "tags": "A,B"}]})
        assert out == {"心愿原野": {"A", "B"}}

    def test_legacy_world_field(self):
        out = ess._parse_dir_config({"dir_config": [{"id": 1, "world": 1, "tags": ["A"]}]})
        assert out == {"心愿原野": {"A"}}


class TestContextAndColumns:
    def test_columns_include_all_regions_and_xixiya(self):
        from gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_explore_stats import build_explore_context

        stats = ess.build_explore_stats(
            _static(),
            _user_info(),
            xixiya={"star": 52, "dew": 126},
            res_max={"xixiya_whimsystar_max": 328, "xixiya_dew_max": 1860},
        )
        context = build_explore_context(stats)
        names = [r["name"] for col in context["columns"] for r in col]
        # fixture 三个分区 + 西西亚, 全部进双列
        assert names == ["心愿原野", "伊赞之土", "蜗牛城", "西西亚"]
        # overall 只计点位口径地区, 不含西西亚官方分母
        assert context["overall"]["collected"] == sum(r["collected"] for r in stats["regions"])
        assert context["overall"]["total"] == sum(r["total"] for r in stats["regions"])

    def test_split_columns_two_non_empty(self):
        from gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_explore_stats import _split_columns

        entries = [{"rows": [1] * 9}, {"rows": [1] * 9}, {"rows": [1] * 8}]
        left, right = _split_columns(entries)
        assert left and right


class TestStaticFetchFailure:
    class _Resp:
        def __init__(self, status):
            self.status = status

        async def read(self):
            return b""

        async def json(self, content_type=None):
            return {}

    class _Ctx:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *args):
            return False

    class _Session500:
        def post(self, *args, **kwargs):
            return TestStaticFetchFailure._Ctx(TestStaticFetchFailure._Resp(500))

    @pytest.fixture(autouse=True)
    def _clean_cache(self):
        ess.reset_cache()
        yield
        ess.reset_cache()

    @pytest.mark.asyncio
    async def test_non_200_any_endpoint_returns_none(self, monkeypatch):
        monkeypatch.setattr(ess, "get_api_session", lambda: self._Session500())
        assert await ess._fetch_static_points(1106) is None

    @pytest.mark.asyncio
    async def test_failure_does_not_poison_cache(self, monkeypatch):
        monkeypatch.setattr(ess, "get_api_session", lambda: self._Session500())
        assert await ess.get_static_points() is None
        assert ess._static_cache is None
