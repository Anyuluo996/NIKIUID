# -*- coding: utf-8 -*-
"""探索统计卡片渲染性能基准

用 D:\\app\\niki\\_live_map_api_20261129 真实数据, 分阶段计时 + 端到端 10 次。
预热两次后测量(图标磁盘缓存/模板编译均为热态, 对应生产稳态)。

用法: python _render_explore_bench.py  (在插件仓库根目录执行)
"""

import sys
import json
import time
import asyncio
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, r"D:\app\gsuid_core")
sys.path.insert(0, str(PLUGIN_ROOT))

CAPTURE = Path(r"D:\app\niki\_live_map_api_20261129")

import logging  # noqa: E402, TID251 (独立基准脚本, 不走 core 日志面)

logging.basicConfig(level=logging.ERROR)

XXIYIA = {"star": 52, "dew": 126}
RES_MAX = {"xixiya_whimsystar_max": 328, "xixiya_dew_max": 1860}
ROUNDS = 10


async def main() -> None:
    from _render_explore_preview import load_static
    from NIKIUID.utils.render_image import render_html_to_image
    from NIKIUID.utils.render_explore_stats import (
        TEMPLATE_NAME,
        render_explore_card,
        build_explore_context,
        localize_explore_icons,
    )
    from NIKIUID.utils.resource.RESOURCE_PATH import NIKI_TEMPLATES
    from NIKIUID.utils.services.explore_stats_service import build_explore_stats

    static = load_static()
    user_info = json.loads((CAPTURE / "map_user_info.json").read_text(encoding="utf-8")).get("data") or {}
    stats = build_explore_stats(static, user_info, xixiya=XXIYIA, res_max=RES_MAX)

    async def render_once():
        return await render_explore_card(stats, render_fn=lambda html: render_html_to_image(html, max_width=640))

    # 预热(图标缓存/模板编译/渲染器初始化)
    await render_once()
    await render_once()

    # 分阶段计时(单次, 热态)
    t0 = time.perf_counter()
    context = build_explore_context(stats)
    t1 = time.perf_counter()
    icon_urls = [r["icon_url"] for reg in context["regions"] for r in reg["rows"]]
    icon_map = await localize_explore_icons(icon_urls)
    for reg in context["regions"]:
        for r in reg["rows"]:
            r["icon"] = icon_map.get(r["icon_url"], "")
    if context["xixiya"]:
        for r in context["xixiya"]["rows"]:
            r["icon"] = icon_map.get(r["icon_url"], "")
    t2 = time.perf_counter()
    html = NIKI_TEMPLATES.get_template(TEMPLATE_NAME).render(**context)
    t3 = time.perf_counter()
    image = await render_html_to_image(html, max_width=640)
    t4 = time.perf_counter()

    print("== 分阶段(热态, 单次) ==")
    print(f"上下文构建   {(t1 - t0) * 1000:7.1f} ms")
    print(f"图标定位(缓存) {(t2 - t1) * 1000:7.1f} ms")
    print(f"HTML 渲染    {(t3 - t2) * 1000:7.1f} ms  (html {len(html) // 1024} KB)")
    print(f"pytakumi 出图 {(t4 - t3) * 1000:7.1f} ms  (png {len(image) // 1024} KB)")
    print(f"合计         {(t4 - t0) * 1000:7.1f} ms")

    # 端到端 10 次
    times = []
    for _ in range(ROUNDS):
        start = time.perf_counter()
        await render_once()
        times.append((time.perf_counter() - start) * 1000)
    times.sort()
    print(f"\n== 端到端 {ROUNDS} 次(热态) ==")
    print(f"min {times[0]:.0f} ms / avg {sum(times) / len(times):.0f} ms / max {times[-1]:.0f} ms")


if __name__ == "__main__":
    asyncio.run(main())
