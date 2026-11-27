# -*- coding: utf-8 -*-
# 星冕池(8星)共鸣抽数测试 —— 2026-11-27 新池「谁将群星归还尘世」
#
# 末尾 TestAuditRegressions 是独立审计发现的 4 个缺陷的回归用例
#
# 线上对照(奇想手账 共鸣衣橱卡片):
#   套装 10529「于此重见繁星」/ 卡池 83 / level 8
#   平均共鸣次数 17.9 / 总计共鸣次数 179 / 12 件(10 抽到 + 2 盲盒赠送)
#   单件: 19|20|20|20|16|18|20|19|9|18|赠|赠

import json
import asyncio
from pathlib import Path

import pytest

from gsuid_core.plugins.NIKIUID.NIKIUID.utils.parser import (
    CommandParseError,
    parse_prefixed_command,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.niki_gacha_page import page_router
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_wardrobe_card import (
    _matches_pool_type,
    build_wardrobe_context,
)
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.resource.RESOURCE_PATH import NIKI_TEMPLATES
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services.draw_num_service import (
    compute_draw_info,
    compute_pool_stats,
    merge_draw_info_to_suit_card_list,
    parse_note_book_info_with_suit_list,
)

# 池 83 的星冕(8星)抽取记录: (cloth_id, pool_cnt, times_from_last_star_crown)
CROWN_RECORDS = [
    ("2020940529", 17, 17),
    ("2020200529", 26, 8),
    ("2020720529", 45, 18),
    ("2020100529", 65, 19),
    ("2020890529", 83, 17),
    ("2020900529", 99, 15),
    ("2020770529", 119, 19),
    ("2020760529", 139, 19),
    ("2020710529", 159, 19),
    ("2020790529", 178, 18),
]

# 套装 12 件部件(API 顺序)
CLOTH_TYPES = [
    ("2020720529", "帽子"),
    ("2020710529", "发饰"),
    ("2020100529", "发型"),
    ("2020760529", "项圈"),
    ("2020770529", "手套"),
    ("2020900529", "连衣裙"),
    ("2020940529", "挂饰"),
    ("2020200529", "外套"),
    ("2020600529", "鞋子"),
    ("2020890529", "星冕部件"),
    ("2020920529", "面饰"),
    ("2020790529", "特殊"),
]

# 线上单件共鸣次数(赠的两件不在 gacha_list 里)
EXPECTED = {
    "2020720529": 19,
    "2020710529": 20,
    "2020100529": 20,
    "2020760529": 20,
    "2020770529": 20,
    "2020900529": 16,
    "2020940529": 18,
    "2020200529": 9,
    "2020890529": 18,
    "2020790529": 19,
}


def _suit():
    return {
        "suit_id": "10529",
        "level": 8,
        "card_type": 2,
        "card_pool_id": "83",
        "name": [{"lang": "zh-cn", "text": "于此重见繁星"}],
        "card_pool_name": [{"lang": "zh-cn", "text": "谁将群星归还尘世"}],
        "cloths": json.dumps(
            [
                {"cloth_id": cid, "display_type": dt, "image": "https://example.com/" + cid + ".png"}
                for cid, dt in CLOTH_TYPES
            ],
            ensure_ascii=False,
        ),
        "evolutions1": json.dumps(
            {
                "evolution_suit_id": "1052902",
                "evolution_suit_name": [{"lang": "zh-cn", "text": "于此重见繁星·泣心"}],
            },
            ensure_ascii=False,
        ),
        "card_start_time": "2026-11-27 04:15:00",
        "preview_image": "https://example.com/preview.png",
    }


def _gacha():
    return [
        {
            "result": cid,
            "rarity": "8",
            "card_pool_id": "83",
            "pool_cnt": pc,
            "times_from_last_star_crown": sc,
            "times_from_last_five_stars": 0,
            "times_from_last_four_stars": 0,
        }
        for cid, pc, sc in CROWN_RECORDS
    ]


def _info():
    info = compute_draw_info(_gacha(), [_suit()], owned_suit_ids={"10529", "1052902"})
    assert info is not None
    return info


class TestStarCrownDrawNums:
    # 星冕池单件共鸣次数 = times_from_last_star_crown + 1

    def test_per_cloth_draw_nums(self):
        info = _info()
        suit = info["10529"]
        got = {c.cloth_id: c.draw_num_first for c in suit.cloths if c.draw_num_first}
        assert got == EXPECTED

    def test_total_and_average(self):
        suit = _info()["10529"]
        assert suit.total_draw_num == 179
        assert suit.average_draw_num == 17.9
        assert suit.collected_count == 10

    def test_gift_pieces_are_zero(self):
        suit = _info()["10529"]
        zero = {c.cloth_id for c in suit.cloths if not c.draw_num_first}
        assert zero == {"2020600529", "2020920529"}


class TestStarCrownPoolStats:
    # 限定五星并入星冕池, 同时保留独立星冕分组

    def test_limited_5_includes_crown(self):
        stats = compute_pool_stats([_suit()], _info(), {"10529", "1052902"})
        assert stats["limited_5"].pool_suits == 1
        assert stats["limited_5"].total_draw == 179
        assert stats["limited_5"].owned_clothes == 10

    def test_crown_group_exists(self):
        stats = compute_pool_stats([_suit()], _info(), {"10529", "1052902"})
        assert stats["limited_8"].pool_suits == 1
        assert stats["limited_8"].total_draw == 179


class TestStarCrownFilters:
    # 分组筛选: 限定五星含星冕, 星冕分组只含星冕

    def test_matches_pool_type(self):
        suit = _suit()
        assert _matches_pool_type(suit, "limited_5") is True
        assert _matches_pool_type(suit, "limited_8") is True
        assert _matches_pool_type(suit, "limited_4") is False
        assert _matches_pool_type(suit, "permanent_5") is False

    def test_wardrobe_context_groups(self):
        merged = merge_draw_info_to_suit_card_list([_suit()], _info())
        data = {
            "state": {
                "suitCardListData": merged,
                "reasonaceCardData": {"ownedSuitIds": ["10529"], "poolStats": {}},
            }
        }
        ctx5 = build_wardrobe_context(data, "limited_5", None, None, "all", page_size=99)
        ctx8 = build_wardrobe_context(data, "limited_8", None, None, "all", page_size=99)
        ctx4 = build_wardrobe_context(data, "limited_4", None, None, "all", page_size=99)
        assert ctx5 is not None and len(ctx5["clothes"]) == 1
        assert ctx8 is not None and len(ctx8["clothes"]) == 1
        assert ctx4 is None
        assert ctx8["pool_label"] == "星冕套装"


class TestStarCrownCommandTokens:
    # 命令参数: 星冕 / 8星 / 8

    def test_tokens(self):
        assert parse_prefixed_command("nk抽卡星冕").pool_type == "limited_8"
        assert parse_prefixed_command("nk抽卡8星").pool_type == "limited_8"
        assert parse_prefixed_command("nk抽卡8").pool_type == "limited_8"
        assert parse_prefixed_command("nk抽卡详情星冕").pool_type == "limited_8"

    def test_default_is_limited_5(self):
        assert parse_prefixed_command("nk抽卡").pool_type == "limited_5"


class TestStarCrownGiftPieces:
    # 盲盒赠送件: 有所有权(计入集齐), 但不计抽数与均值分母

    def _info_with_gifts(self):
        info = compute_draw_info(
            _gacha(),
            [_suit()],
            owned_suit_ids={"10529", "1052902"},
            gift_cloth_ids={"2020600529", "2020920529"},
        )
        assert info is not None
        return info

    def test_gift_pieces_owned(self):
        suit = self._info_with_gifts()["10529"]
        gifts = {c.cloth_id for c in suit.cloths if c.is_gift}
        assert gifts == {"2020600529", "2020920529"}
        assert all(c.owned for c in suit.cloths if c.is_gift)

    def test_gift_not_counted_in_draw_total(self):
        suit = self._info_with_gifts()["10529"]
        assert suit.total_draw_num == 179
        assert suit.average_draw_num == 17.9
        assert suit.collected_count == 10

    def test_owned_cloth_count_includes_gift(self):
        merged = merge_draw_info_to_suit_card_list([_suit()], self._info_with_gifts())
        ctx = build_wardrobe_context(
            {
                "state": {
                    "suitCardListData": merged,
                    "reasonaceCardData": {"ownedSuitIds": ["10529"], "poolStats": {}},
                }
            },
            "limited_8",
            None,
            None,
            "all",
            page_size=99,
        )
        assert ctx is not None
        assert ctx["clothes"][0]["ownedClothCount"] == 12
        assert ctx["clothes"][0]["isCollected"] is True

    def test_note_book_extracts_gift_ids(self):
        note = {
            "info_from_self": {
                "gacha_list": _gacha(),
                "suit_list": ["10529"],
                "cloth_random_box_list": [
                    {"reward_item_id": "2020600529"},
                    {"reward_item_id": "2020920529"},
                ],
            }
        }
        info = parse_note_book_info_with_suit_list(note, [_suit()])
        assert info is not None
        gifts = {c.cloth_id for c in info["10529"].cloths if c.is_gift}
        assert gifts == {"2020600529", "2020920529"}


class TestAuditRegressions:
    # 独立审计发现的缺陷回归用例(2026-11-27)

    def test_banner_badge_gift_class_only_on_gift(self):
        # F1: gift 类只能落在赠件角标上, 否则所有角标都会被染成赠件配色
        tpl = NIKI_TEMPLATES.get_template("wardrobe_banner_dark.html")
        cloths = [
            {
                "clothId": "c%d" % i,
                "name": "",
                "displayType": "头部",
                "image": "",
                "drawNumFirst": 19,
                "drawNumSecond": 0,
                "gift": False,
                "owned": True,
            }
            for i in range(10)
        ]
        cloths.append(
            {
                "clothId": "g1",
                "name": "",
                "displayType": "鞋子",
                "image": "",
                "drawNumFirst": 0,
                "drawNumSecond": 0,
                "gift": True,
                "owned": True,
            }
        )
        suit = {
            "subSuit": "于此重见繁星",
            "bigSuit": "谁将群星归还尘世",
            "level": 8,
            "cardType": 2,
            "poolType": "limited",
            "avgDrawNum": 17.9,
            "totalDrawNum": 179,
            "collectedCount": 10,
            "ownedClothCount": 11,
            "actualDrawCount": 189,
            "evolutionCount": 1,
            "evolutionTotal": 3,
            "isCollected": True,
            "imgUrl": "",
            "timestamp": 1795000000,
            "cloths": cloths,
        }
        ctx = {
            "nickname": "anyul",
            "role_id": "101033914",
            "level": 98,
            "avatar_path": "",
            "pool_type": "limited_8",
            "pool_label": "星冕套装",
            "pool_subtitle": "星冕限定典藏名录",
            "spotlight": None,
            "filter_mode": "drawn",
            "page": 1,
            "total_pages": 1,
            "owned_count": 1,
            "suit_count": 1,
            "total_draws": 189,
            "avg_draw": 18.9,
            "total_collected": 10,
            "total_evolutions": 1,
            "max_evolutions": 3,
            "clothes": [suit],
            "clothes_json": "[]",
            "icon_path": "images/icon",
            "update_time": "2026-11-27 18:00",
        }
        html = tpl.render(**ctx)
        assert html.count('class="item-badge gift"') == 1
        assert html.count('class="item-badge"') == 10
        assert ">赠<" in html

    def test_malformed_box_list_keeps_data(self):
        # F3: 畸形盲盒列表不得让整套共鸣数据变空(None)
        note = {
            "info_from_self": {
                "gacha_list": _gacha(),
                "suit_list": ["10529"],
                "cloth_random_box_list": ["not-a-dict", None, 42],
            }
        }
        info = parse_note_book_info_with_suit_list(note, [_suit()])
        assert info is not None
        assert info["10529"].total_draw_num == 179
        assert info["10529"].average_draw_num == 17.9
        assert not any(c.is_gift for c in info["10529"].cloths)

    def test_page_payload_crown_groups(self, monkeypatch):
        # F2: 网页端星冕分组存在, 且限定五星分组也含星冕套装

        async def _noop(*_a, **_k):
            return None

        monkeypatch.setattr(page_router, "bulk_download_icons", _noop, raising=False)
        monkeypatch.setattr(page_router, "bulk_convert_webp", _noop, raising=False)
        cloths = [
            {
                "clothId": "1%s%02d" % ("10529", i),
                "name": "",
                "displayType": "头部",
                "image": "",
                "drawNumFirst": 179 if i == 0 else 1,
                "drawNumSecond": 0,
                "gift": False,
            }
            for i in range(12)
        ]
        suit = {
            "suit_id": "10529",
            "level": 8,
            "card_type": 2,
            "card_pool_id": "83",
            "name": [{"lang": "zh-cn", "text": "于此重见繁星"}],
            "card_pool_name": [{"lang": "zh-cn", "text": "谁将群星归还尘世"}],
            "preview_image": "",
            "card_start_timestamp": 1795000000,
            "totalDrawNum": 179,
            "averageDrawNum": 17.9,
            "collectedCount": 10,
            "evolutionCount": 1,
            "evolutionTotal": 3,
            "cloths": json.dumps(
                [{"cloth_id": c["clothId"], "display_type": c["displayType"], "image": ""} for c in cloths],
                ensure_ascii=False,
            ),
            "clothDetails": cloths,
        }
        data = {
            "state": {
                "suitCardListData": [suit],
                "reasonaceCardData": {"ownedSuitIds": ["10529"]},
                "userData": {},
            }
        }
        payload = asyncio.run(
            page_router.build_page_payload(
                data,
                {"user_info": {"role": {"uid": "101", "nickname": "anyul", "level": 99}}},
                lambda uid: Path("") / uid,
                "https://nik.example.com",
            )
        )
        assert payload is not None
        by_key = {p["key"]: p for p in payload["pools"]}
        assert "limited_8" in by_key
        assert by_key["limited_8"]["label"] == "星冕限定"
        names8 = [s["name"] for s in by_key["limited_8"]["suits"]]
        names5 = [s["name"] for s in by_key["limited_5"]["suits"]]
        assert "于此重见繁星" in names8
        assert "于此重见繁星" in names5

    def test_page_number_wins_over_pool_token(self):
        # F4: 明确页码写法(8页/5页)不能被池 token("8"/"5")抢走
        assert parse_prefixed_command("nk抽卡8页").page == 8
        assert parse_prefixed_command("nk抽卡5页").page == 5
        assert parse_prefixed_command("nk抽卡第8页").page == 8
        assert parse_prefixed_command("nk抽卡p8").page == 8
        assert parse_prefixed_command("nk抽卡8").pool_type == "limited_8"
        assert parse_prefixed_command("nk抽卡8").page == 1

    def test_crown_icon_asset(self):
        # 8 星皇冠素材: 官网静态资源 crown-rating(120x88, 带透明通道)
        from PIL import Image

        from gsuid_core.plugins.NIKIUID.NIKIUID.utils.resource.RESOURCE_PATH import TEMPLATE_PATH

        root = Path(TEMPLATE_PATH).parent
        for rel in ("images/icon/星冕.webp", "templates/images/icon/星冕.webp"):
            path = root / rel
            assert path.exists(), f"缺少星冕图标: {rel}"
            with Image.open(path) as im:
                assert im.format == "WEBP"
                assert im.size == (120, 88)
                assert im.mode == "RGBA"
                alpha = im.getchannel("A")
                assert alpha.getbbox() is not None, "星冕图标是空图"

    def test_invalid_page_rejected(self):
        # R2: 页码必须 >= 1(旧实现下 "0页" 会既不消费也不报错, 在 while 里空转)
        with pytest.raises(CommandParseError):
            parse_prefixed_command("nk抽卡0页")
        with pytest.raises(CommandParseError):
            parse_prefixed_command("nk抽卡p0")
