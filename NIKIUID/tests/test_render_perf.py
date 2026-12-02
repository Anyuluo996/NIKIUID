"""渲染提速链路的回归测试(缩略图 / 原子写 / 渲染缓存键)。

背景: 抽卡详情渲染原本把原图直接 base64 内联, 单页 HTML 撑到 27MB。
本次改成缩略图 + 降采样 + 渲染缓存, 这里锁住三个容易回退的点:

1. 缩略图文件名必须带边长后缀 —— 否则网页链路(256)与渲染链路(320)
   共用目录时会互相覆盖, 且"文件比源新即可复用"的判断会误判。
2. 转码写文件必须是原子的 —— 多用户并发转同一张图时, 直接写目标文件
   可能让另一个协程读到半截 WebP, 渲染直接失败。
3. 渲染缓存键必须包含全局统计 —— 页头套数/总抽数是按全部套装算的,
   只用本页套装做键的话, "本页没变但别的页变了"会命中旧缓存。
"""

import io
from pathlib import Path

from PIL import Image

from gsuid_core.plugins.NIKIUID.NIKIUID.utils.render_wardrobe_card import _render_cache_key
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services.image_service import (
    webp_name,
    thumb_name,
    convert_png_to_webp,
    prepare_inline_asset,
)


def _png_bytes(size=400, color=(200, 60, 60, 255)) -> bytes:
    im = Image.new("RGBA", (size, size), color)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class TestThumbNaming:
    def test_size_suffix(self):
        """缩略图名必须带边长, 且与网页资产名不冲突。"""
        assert thumb_name("c_01.png", 160) == "c_01_160.webp"
        assert thumb_name("c_01.png", 320) == "c_01_320.webp"
        assert thumb_name("c_01", 160) == "c_01_160.webp"

    def test_differs_from_web_asset_name(self):
        """渲染链路(带后缀) 与 网页链路(无后缀) 不能撞名。"""
        assert thumb_name("c_01.png", 320) != webp_name("c_01.png")


class TestAtomicWrite:
    def test_no_tmp_left_behind(self, tmp_path: Path):
        src = tmp_path / "big.png"
        src.write_bytes(_png_bytes(400))
        dst = tmp_path / "big.webp"
        assert convert_png_to_webp(src, dst, 320, 80) is True
        assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []
        with Image.open(dst) as im:
            assert im.format == "WEBP"
            assert max(im.size) <= 320

    def test_idempotent_reuse(self, tmp_path: Path):
        src = tmp_path / "big.png"
        src.write_bytes(_png_bytes(400))
        dst = tmp_path / "big.webp"
        assert convert_png_to_webp(src, dst, 320, 80) is True
        mtime = dst.stat().st_mtime
        assert convert_png_to_webp(src, dst, 320, 80) is True
        assert dst.stat().st_mtime == mtime


class TestPrepareInlineAsset:
    def test_small_image_untouched(self, tmp_path: Path):
        src = tmp_path / "s.png"
        src.write_bytes(_png_bytes(100))
        assert prepare_inline_asset(src, 1024) == src

    def test_large_image_downsampled(self, tmp_path: Path, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services import image_service

        monkeypatch.setattr(image_service, "RENDER_ASSET_CACHE_DIR", tmp_path / "cache")
        src = tmp_path / "big.png"
        src.write_bytes(_png_bytes(2000))
        out = prepare_inline_asset(src, 1024)
        assert out != src
        assert out.exists()
        with Image.open(out) as im:
            assert max(im.size) <= 1024

    def test_cached_second_call(self, tmp_path: Path, monkeypatch):
        from gsuid_core.plugins.NIKIUID.NIKIUID.utils.services import image_service

        monkeypatch.setattr(image_service, "RENDER_ASSET_CACHE_DIR", tmp_path / "cache")
        src = tmp_path / "big.png"
        src.write_bytes(_png_bytes(2000))
        first = prepare_inline_asset(src, 1024)
        mtime = first.stat().st_mtime
        second = prepare_inline_asset(src, 1024)
        assert second == first
        assert second.stat().st_mtime == mtime


class TestRenderCacheKey:
    def _ctx(self, **over):
        ctx = {
            "nickname": "anyul",
            "role_id": "101033914",
            "level": 99,
            "avatar_path": "file:///x/avatar.png",
            "clothes": [{"subSuit": "初雪", "totalDrawNum": 80}],
            "owned_count": 14,
            "suit_count": 98,
            "total_draws": 2543,
            "avg_draw": 16.1,
            "total_collected": 158,
            "total_evolutions": 0,
            "max_evolutions": 0,
            "total_pages": 2,
        }
        ctx.update(over)
        return ctx

    def _key(self, ctx, **kw):
        args = {
            "context": ctx,
            "template_name": "wardrobe_banner_dark.html",
            "pool_type": "limited_5",
            "filter_mode": "drawn",
            "page": 1,
            "page_size": 8,
        }
        args.update(kw)
        return _render_cache_key(**args)

    def test_same_input_same_key(self):
        assert self._key(self._ctx()) == self._key(self._ctx())

    def test_global_stats_change_changes_key(self):
        """别的页抽数变了 -> 页头统计变了 -> 必须换键, 否则命中旧图。"""
        base = self._key(self._ctx())
        changed = self._ctx()
        changed["total_draws"] = 2600
        changed["suit_count"] = 99
        assert self._key(changed) != base

    def test_page_suits_change_changes_key(self):
        base = self._key(self._ctx())
        changed = self._ctx(clothes=[{"subSuit": "初雪", "totalDrawNum": 81}])
        assert self._key(changed) != base

    def test_params_change_changes_key(self):
        base = self._key(self._ctx())
        assert self._key(self._ctx(), page=2) != base
        assert self._key(self._ctx(), template_name="wardrobe_couture.html") != base
        assert self._key(self._ctx(), pool_type="limited_4") != base
        assert self._key(self._ctx(), filter_mode="all") != base
        assert self._key(self._ctx(), extra="w1600") != base

    def test_user_change_changes_key(self):
        base = self._key(self._ctx())
        assert self._key(self._ctx(role_id="999999999")) != base
        assert self._key(self._ctx(avatar_path="file:///y/avatar.png")) != base

    def test_evolution_stats_change_changes_key(self):
        base = self._key(self._ctx())
        assert self._key(self._ctx(total_evolutions=3, max_evolutions=9)) != base
        assert self._key(self._ctx(clothes=[{"subSuit": "初雪", "totalDrawNum": 80, "evolutionCount": 2}])) != base
