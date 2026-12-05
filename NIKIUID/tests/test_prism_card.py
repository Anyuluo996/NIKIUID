"""共鸣棱镜(新抽卡卡片 + 新抽卡页面)单元测试与回归校验。"""

import json
import asyncio
from pathlib import Path

import pytest

from gsuid_core.plugins.NIKIUID.NIKIUID.utils import render_prism_card as rp_card
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.parser import (
    parse_gacha_args_text,
    parse_prefixed_command,
    should_handle_compact_gacha_message,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.resource.RESOURCE_PATH import NIKI_TEMPLATES

LOGIN_INFO = {"user_info": {"role": {"uid": "101", "nickname": "anyul", "level": 99}}}


@pytest.fixture(autouse=True)
def _no_icon_download(monkeypatch):
    """屏蔽图标真实下载(测试用假 URL, 不出网)。"""

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(page_router, "bulk_download_icons", _noop, raising=False)


def _cloth(i: int, first: int = 0, second: int = 0, gift: bool = False):
    return {
        "clothId": f"c{i:02d}",
        "name": "",
        "displayType": ("发型", "连衣裙", "鞋子")[i % 3],
        "image": "",
        "drawNumFirst": first,
        "drawNumSecond": second,
        "gift": gift,
    }


def _suit(
    suit_id: str,
    *,
    level: int = 5,
    card_type: int = 2,
    draws: int = 120,
    avg: float = 15.0,
    ts: int = 1700000000,
    cloths=None,
    with_details: bool = True,
    evo: tuple[int, int] = (1, 3),
):
    if cloths is None:
        cloths = [_cloth(i, first=10 if with_details else 0) for i in range(8)]
    payload = {
        "suit_id": str(suit_id),
        "level": level,
        "card_type": card_type,
        "card_pool_id": "2",
        "name": [{"lang": "zh-cn", "text": f"套装{suit_id}"}],
        "card_pool_name": [{"lang": "zh-cn", "text": f"池{suit_id}"}],
        "preview_image": f"https://cdn.example.com/s_{suit_id}.png",
        "card_start_timestamp": ts,
        "totalDrawNum": draws,
        "averageDrawNum": avg,
        "collectedCount": sum(1 for c in cloths if c["drawNumFirst"] > 0 or c["gift"]) if with_details else len(cloths),
        "evolutionCount": evo[0],
        "evolutionTotal": evo[1],
        "cloths": json.dumps(
            [{"cloth_id": c["clothId"], "display_type": c["displayType"], "image": c["image"]} for c in cloths]
        ),
    }
    if with_details:
        payload["clothDetails"] = cloths
    return payload


def _data(suits, owned_ids=()):
    return {
        "state": {
            "suitCardListData": suits,
            "reasonaceCardData": {"ownedSuitIds": list(owned_ids)},
            "userData": {"role_id": "101", "nickname": "anyul", "level": 99},
        }
    }


class TestPieceTier:
    def test_boundaries(self):
        assert rp_card.piece_tier(0) == "none"
        assert rp_card.piece_tier(1) == "lucky"
        assert rp_card.piece_tier(7) == "lucky"
        assert rp_card.piece_tier(8) == "mid"
        assert rp_card.piece_tier(14) == "mid"
        assert rp_card.piece_tier(15) == "high"
        assert rp_card.piece_tier(19) == "high"
        assert rp_card.piece_tier(20) == "pity"
        assert rp_card.piece_tier(0, gift=True) == "gift"


class TestPrismCommandParsing:
    def test_prefixed_prism(self):
        p = parse_prefixed_command("nk抽卡棱镜")
        assert p is not None and p.kind == "gacha_prism" and p.page == 1

    def test_prefixed_prism_args(self):
        p = parse_prefixed_command("nkck棱镜全4第2页")
        assert p is not None
        assert p.kind == "gacha_prism"
        assert p.filter_mode == "all"
        assert p.pool_type == "limited_4"
        assert p.page == 2

    def test_prism_page_not_shadowed_by_prism(self):
        for cmd in ("nk抽卡棱镜页面", "nkck棱镜网页", "niki抽卡棱镜页面"):
            p = parse_prefixed_command(cmd)
            assert p is not None and p.kind == "gacha_prism_page"

    def test_args_text_prism(self):
        assert parse_gacha_args_text("棱镜p3").kind == "gacha_prism"
        assert parse_gacha_args_text("棱镜p3").page == 3
        assert parse_gacha_args_text("棱镜页面").kind == "gacha_prism_page"

    def test_compact_routing(self):
        assert should_handle_compact_gacha_message("nk抽卡棱镜") is False
        assert should_handle_compact_gacha_message("nk抽卡棱镜页面") is False
        assert should_handle_compact_gacha_message("nk抽卡棱镜4") is False
        assert should_handle_compact_gacha_message("nk抽卡4") is True


class TestPrismContextAndRender:
    def test_context_with_piece_details_and_pagination(self):
        suits = [
            _suit("301", draws=40, avg=5.0, ts=1700000100, cloths=[_cloth(i, first=5) for i in range(8)]),
            _suit(
                "302",
                draws=130,
                avg=16.2,
                ts=1700000200,
                cloths=[_cloth(0, first=20), _cloth(1, first=16), _cloth(2, first=0, gift=True), _cloth(3, first=0)],
            ),
            _suit("303", level=8, draws=180, avg=18.0, ts=1700000300, cloths=[_cloth(i, first=12) for i in range(10)]),
        ]
        data = _data(suits, owned_ids=["301", "303"])

        ctx1 = rp_card.build_prism_context(data, "limited_5", LOGIN_INFO, None, "all", page=1, page_size=2)
        assert ctx1 is not None
        assert ctx1["has_piece_details"] is True
        assert ctx1["total_pages"] == 2
        assert len(ctx1["cards"]) == 2
        assert len(ctx1["rows"]) == 1
        assert ctx1["cards"][0]["lv_cls"] == "lv8"
        assert ctx1["cards"][0]["lv_text"] == "星冕"
        assert ctx1["cards"][0]["lv_icon"] == "星冕"

        # 分布统计必须覆盖全部 3 套(8+4+10 = 22 件中 21 件已出), 不能只算第 1 页
        dist_map = {b["key"]: b["count"] for b in ctx1["dist_bars"]}
        assert dist_map == {"lucky": 8, "mid": 10, "high": 1, "pity": 1, "gift": 1}

        ctx2 = rp_card.build_prism_context(data, "limited_5", LOGIN_INFO, None, "all", page=2, page_size=2)
        assert ctx2 is not None
        assert len(ctx2["cards"]) == 1
        assert ctx2["cards"][0]["name"] == "套装301"

    def test_legacy_cache_fallback_without_cloth_details(self):
        suits = [
            _suit("401", level=4, draws=28, avg=4.1, ts=1700000100, with_details=False, evo=(0, 1)),
            _suit("402", level=4, draws=64, avg=8.0, ts=1700000200, with_details=False, evo=(1, 1)),
        ]
        data = _data(suits, owned_ids=["401", "402"])
        ctx = rp_card.build_prism_context(data, "limited_4", LOGIN_INFO, None, "all", page=1, page_size=8)
        assert ctx is not None
        assert ctx["has_piece_details"] is False
        assert ctx["cards"][0]["status_cls"] == "ok"
        assert ctx["cards"][0]["progress_pct"] == 100.0
        dist_map = {b["key"]: b["count"] for b in ctx["dist_bars"]}
        assert dist_map["lucky"] == 1 and dist_map["high"] == 1

    def test_render_prism_card_caches_output(self, monkeypatch):
        rp_card._RENDER_CACHE.clear()
        calls = []

        async def fake_render(html, pool="", num=0):
            calls.append(len(html))
            assert "共鸣衣橱" in html
            # 星级用图片资产, 不再是文字胶囊
            assert "images/icon/" in html and "lv-ico" in html and "lv-tag" not in html
            # 四列紧凑标本卡 + 圆形部件图标 + 图标下方抽数 + 进化次数
            assert "pcell" in html and "pnum" in html and "sp-evo" in html
            assert "border-radius: 999px" in html
            return b"PNG_BYTES"

        async def _no_dl(*args, **kwargs):
            return None

        monkeypatch.setattr("gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_wardrobe_card.bulk_download_icons", _no_dl)
        data = _data([_suit("501")], owned_ids=["501"])
        b1 = asyncio.run(rp_card.render_prism_card(data, "limited_5", LOGIN_INFO, None, fake_render, "drawn", 1))
        b2 = asyncio.run(rp_card.render_prism_card(data, "limited_5", LOGIN_INFO, None, fake_render, "drawn", 1))
        assert b1 == b"PNG_BYTES" and b2 == b"PNG_BYTES"
        assert len(calls) == 1


class TestPrismPartNumbers:
    def test_no_pagination_all_suits_in_one_image(self):
        # 不分页: 全部套装一张图, 四列网格
        assert rp_card.PRISM_PAGE_SIZE >= 10**6
        assert rp_card.PRISM_COLUMNS == 4
        suits = [_suit(str(800 + i)) for i in range(7)]
        ctx = rp_card.build_prism_context(_data(suits), "limited_5", LOGIN_INFO, None, "all")
        assert ctx is not None
        assert ctx["total_pages"] == 1
        assert len(ctx["cards"]) == 7
        assert [len(r) for r in ctx["rows"]] == [4, 3]
        assert ctx["columns"] == 4

    def test_num_text_for_details_and_legacy_cache(self):
        suits = [
            _suit("701", cloths=[_cloth(0, first=7), _cloth(1, first=20), _cloth(2, first=0, gift=True), _cloth(3, first=0)]),
            _suit("702", with_details=False),
            _suit("703", with_details=False, draws=0, avg=0.0),
        ]
        ctx = rp_card.build_prism_context(_data(suits, owned_ids=["702"]), "limited_5", LOGIN_INFO, None, "all")
        assert ctx is not None
        assert len(ctx["rows"]) == 1
        # 有逐件明细: 真实抽数 / 赠送 / 未抽到占位
        assert [p["num"] for p in ctx["cards"][0]["parts"]] == ["7", "20", "赠", "·"]
        # 旧缓存已齐套: 不伪造单件抽数
        assert all(p["num"] == "" for p in ctx["cards"][1]["parts"])
        # 旧缓存未抽到: 占位
        assert all(p["num"] == "·" for p in ctx["cards"][2]["parts"])


class TestPrismWebPage:
    def test_create_prism_page_and_route(self, monkeypatch):
        async def fake_url():
            return "https://nik.example.com"

        monkeypatch.setattr(page_router, "_gacha_page_url", fake_url)
        monkeypatch.setattr(page_router, "_external_transport", lambda: False)

        ok, msg = asyncio.run(page_router.create_prism_page(_data([_suit("601")], ["601"]), LOGIN_INFO, lambda u: Path(u)))
        assert ok is True
        assert "/niki/gacha/" in msg and "/prism" in msg
        token = msg.split("/niki/gacha/")[1].split("/prism")[0]

        resp = asyncio.run(page_router.niki_gacha_page_prism(token))
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert "共鸣衣橱" in resp.body.decode("utf-8")

        expired = asyncio.run(page_router.niki_gacha_page_prism("missing-token-xyz"))
        assert "页面已过期" in expired.body.decode("utf-8")

    def test_create_prism_page_rejects_external_mode(self, monkeypatch):
        monkeypatch.setattr(page_router, "_external_transport", lambda: True)
        ok, msg = asyncio.run(page_router.create_prism_page(_data([_suit("602")]), LOGIN_INFO, lambda u: Path(u)))
        assert ok is False
        assert "本地模式" in msg

    def test_prism_template_data_path_and_no_tofu(self):
        html = NIKI_TEMPLATES.get_template("niki_gacha_page_prism.html").render()
        assert "/prism" in html and "+ '/data'" in html
        assert "\u25d0" not in html and "\u2726" not in html
        # 页面: 圆形图标 + 部件抽数 + 3 列 × 8 行分享图
        assert "mcell" in html and "mnum" in html and "partNumText" in html
        assert "SHARE_COLS = 4" in html and "SHARE_PER = 1e9" in html
        assert "drawPartIcon" in html and "share-list" in html
        # 资产同源化 + 星级图标资产 + 复用已解码 DOM 图
        assert "assetUrl" in html and "lvIconUrl" in html and "collectDomImages" in html
