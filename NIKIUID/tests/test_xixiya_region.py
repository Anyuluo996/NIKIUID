"""3.0 西西亚回归测试 —— 防止新增区域口径被改坏。

背景: 3.0 版本新增区域「西西亚」(xixiya), 官网前端模块 77727 的口径是:
  xixiya_whimsystar_max = currency_total_acquired[item_id=45].count   # 奇想星
  xixiya_dew_max        = currency_total_acquired[item_id=44].count   # 灵感露珠
注意用的是 currency_total_acquired(累计获取量), 不是 currency_count(持有量),
也不能走 resourceMap 刷点聚合 —— 西西亚尚未进 map/world/config/list。
"""

from gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_journal_card import (
    _RES_MAX_FALLBACK,
    get_regions,
    build_journal_context,
)

# 3.0 exploreResMax.json 实测值(2026-11-28 拉 CDN 校验)
RES_MAX_3_0 = {
    "whimsystar_max": 378,
    "dew_max": 1993,
    "pillar_max": 313,
    "imagine_ballon_max": 56,
    "flame_light_stone_max": 261,
    "imagine_foam_max": 41,
    "worry_free_beads_max": 233,
    "yzzt_whimsystar_max": 627,
    "yzzt_dew_max": 3219,
    "xixiya_whimsystar_max": 328,
    "xixiya_dew_max": 1860,
}

# 线上 note_book 实测(2026-11-28)
LIVE_CURRENCY_COUNT = [
    {"item_id": 8, "count": 365},
    {"item_id": 7, "count": 1926},
    {"item_id": 25, "count": 600},
    {"item_id": 24, "count": 2936},
    {"item_id": 44, "count": 126},
    {"item_id": 45, "count": 52},
]

LIVE_CURRENCY_TOTAL_ACQUIRED = [
    {"item_id": 7, "count": 1926},
    {"item_id": 24, "count": 2936},
    {"item_id": 25, "count": 600},
    {"item_id": 44, "count": 126},
    {"item_id": 45, "count": 52},
]


def _build(user_data: dict, res_max: dict | None = None) -> dict:
    data = {
        "state": {
            "userData": user_data,
            "userSelfData": {},
            "exploreOverview": {
                "resMax": RES_MAX_3_0 if res_max is None else res_max,
                "resourceMap": {},
            },
        }
    }
    return build_journal_context(data)


class TestXixiyaNumerators:
    """西西亚分子: currency_total_acquired 的 item_id 44/45"""

    def test_xixiya_numerators_from_total_acquired(self):
        """线上实测: 奇想星 52, 灵感露珠 126"""
        ctx = _build(
            {
                "currency_total_44": 126,
                "currency_total_45": 52,
            }
        )
        assert ctx["whimsystar_xx"] == 52
        assert ctx["dew_xx"] == 126

    def test_fallback_to_currency_count(self):
        """只有 currency_count 时也能取到值(旧快照兼容)"""
        ctx = _build({"currency_44": 126, "currency_45": 52})
        assert ctx["whimsystar_xx"] == 52
        assert ctx["dew_xx"] == 126

    def test_total_acquired_wins_over_currency_count(self):
        """两者都存在时以 currency_total_acquired 为准(与前端一致)"""
        ctx = _build(
            {
                "currency_44": 10,
                "currency_45": 5,
                "currency_total_44": 126,
                "currency_total_45": 52,
            }
        )
        assert ctx["whimsystar_xx"] == 52
        assert ctx["dew_xx"] == 126

    def test_missing_returns_zero(self):
        """缺失时返回 0 而不是报错"""
        ctx = _build({})
        assert ctx["whimsystar_xx"] == 0
        assert ctx["dew_xx"] == 0


class TestXixiyaDenominators:
    """西西亚分母: exploreResMax 的 xixiya_* 键"""

    def test_denominators_from_res_max(self):
        ctx = _build({})
        assert ctx["xx_whimystar_total"] == 328
        assert ctx["xx_dew_total"] == 1860

    def test_fallback_contains_xixiya_keys(self):
        """兜底分母必须含 3.0 的西西亚键, 否则 CDN 挂掉会显示 0"""
        assert _RES_MAX_FALLBACK["xixiya_whimsystar_max"] == 328
        assert _RES_MAX_FALLBACK["xixiya_dew_max"] == 1860

    def test_fallback_pillar_updated_to_3_0(self):
        """3.0 把流转之柱上限从 240 提到 313"""
        assert _RES_MAX_FALLBACK["pillar_max"] == 313
        assert _RES_MAX_FALLBACK["yzzt_whimsystar_max"] == 627
        assert _RES_MAX_FALLBACK["yzzt_dew_max"] == 3219


class TestXixiyaRegion:
    """区域配置要含西西亚"""

    def test_region_list_contains_xixiya(self):
        regions = get_regions()
        names = [r["name"] for r in regions]
        assert "西西亚" in names

    def test_xixiya_region_items(self):
        xixiya = next(r for r in get_regions() if r["name"] == "西西亚")
        item_names = [i["name"] for i in xixiya["items"]]
        assert item_names == ["奇想星", "灵感露珠"]


class TestCurrencyPassthrough:
    """resonance_service 要把 currency_total_acquired 透传出来"""

    def test_service_exposes_total_acquired(self):
        from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services import resonance_service

        assert hasattr(resonance_service, "fetch_resonance_with_api")
        src = resonance_service.__file__
        with open(src, encoding="utf-8") as f:
            text = f.read()
        assert "currency_total_acquired" in text
        assert "currency_total_{iid}" in text
