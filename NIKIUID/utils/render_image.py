"""HTML → 图片渲染(pytakumi 实现)

调用 gsuid_core 内置的 `render_html_to_bytes`(基于 pytakumi)。

关键差异:
- 返回 bytes 而非文件路径,调用方用 `MessageSegment.image(bytes)` 发送
- pytakumi 只用显式注册的字体(gsuid_core 启动时已注册 MiSans 可变字体),
  模板里 font-family 写 "MiSans" 即可,无需 @font-face 注入
- 本地图片引用需内联成 base64 data URI(见 `_inline_local_images`)
- 布局用 flexbox(不支持 display: table / float)
"""

from __future__ import annotations

import io
import re
import time
import base64
import asyncio
from typing import Any
from pathlib import Path

from gsuid_core.logger import logger
from gsuid_core.utils.html_render import render_html_to_bytes

from .resource.RESOURCE_PATH import USER_DATA_PATH
from .services.image_service import INLINE_MAX_SIDE, prepare_inline_asset

# 渲染最大宽度(像素),影响清晰度。由配置 NikiRenderScale 控制,默认 800
DEFAULT_MAX_WIDTH = 800.0

# 匹配 HTML 里的 <img src="..."> 相对路径,转成 file:// 绝对路径
# 支持 images/icon/xxx 和 单独的文件名
_IMG_SRC_RE = re.compile(r'src="(images/[^"]+)"')
_IMG_SRC_RE_USER = re.compile(r'src="(users/[^"]+)"')
# 匹配 CSS url("images/...") / url(images/...) 形式(背景图等)
_CSS_URL_RE = re.compile(r'url\(\s*["\']?(images/[^"\')]+)["\']?\s*\)')
_CSS_URL_RE_USER = re.compile(r'url\(\s*["\']?(users/[^"\')]+)["\']?\s*\)')


def _path_to_file_url(abs_path: Path) -> str:
    """把绝对路径转成 file:/// URL(Windows 反斜杠转正斜杠)。"""
    return f"file:///{str(abs_path).replace(chr(92), '/')}"


def _absolutize_img_src(html: str, extra_base: Path | None = None) -> str:
    """把 HTML 里的相对图片路径转成 file:// 绝对路径(随后内联成 base64)。

    支持两种引用形式:
    - <img src="images/..."> → src="file:///..."
    - url("images/...") / url(images/...) → url("file:///...")

    支持两种相对前缀:
    - images/...  → 相对插件静态资源目录
    - users/...   → 相对 USER_DATA_PATH
    """
    plugin_root = Path(__file__).resolve().parents[1]

    def _make_src_replacer(prefix_dir: Path) -> Any:
        prefix_resolved = prefix_dir.resolve()

        def repl(m: re.Match[str]) -> str:
            rel = m.group(1)
            abs_path = (prefix_dir / rel).resolve()
            # 路径穿越防护:resolve 后必须仍在 prefix_dir 之下
            if not abs_path.is_relative_to(prefix_resolved):
                logger.warning(f"拒绝越界路径: {rel}")
                return m.group(0)
            if abs_path.exists():
                url = _path_to_file_url(abs_path)
                return f'src="{url}"'
            # 文件不存在,保留原样(让模板的 onerror 兜底)
            return m.group(0)

        return repl

    def _make_url_replacer(prefix_dir: Path) -> Any:
        prefix_resolved = prefix_dir.resolve()

        def repl(m: re.Match[str]) -> str:
            rel = m.group(1)
            abs_path = (prefix_dir / rel).resolve()
            # 路径穿越防护
            if not abs_path.is_relative_to(prefix_resolved):
                logger.warning(f"拒绝越界路径: {rel}")
                return m.group(0)
            if abs_path.exists():
                url = _path_to_file_url(abs_path)
                return f'url("{url}")'
            return m.group(0)

        return repl

    # <img src="images/..."> 与 <img src="users/...">
    html = _IMG_SRC_RE.sub(_make_src_replacer(plugin_root), html)
    html = _IMG_SRC_RE_USER.sub(_make_src_replacer(USER_DATA_PATH), html)
    # CSS url(images/...) 与 url(users/...)
    html = _CSS_URL_RE.sub(_make_url_replacer(plugin_root), html)
    html = _CSS_URL_RE_USER.sub(_make_url_replacer(USER_DATA_PATH), html)

    # 处理 extra_base(用户数据目录下的 avatar.png 等)
    if extra_base is not None:
        extra_re = re.compile(r'src="(avatar\.png)"')

        def repl_extra(m: re.Match[str]) -> str:
            abs_path = (extra_base / m.group(1)).resolve()
            if abs_path.exists():
                url = _path_to_file_url(abs_path)
                return f'src="{url}"'
            return m.group(0)

        html = extra_re.sub(repl_extra, html)

    return html


async def _inline_local_images(html: str, max_side: int = 0) -> str:
    """把被引用的本地图片内联成 base64 data URI。

    pytakumi 对 file:// 的读取不可靠,base64 data URI 最稳。
    同时处理 <img src="file:///..."> 与 CSS url("file:///...")。

    max_side > 0 时, 超过该边长的原图先降采样(静态背景 2MB JPEG → ~0.5MB),
    结果走落盘缓存, 不重复消耗 CPU; 降采样是 CPU 密集的, 丢线程池避免卡事件循环。
    """
    # 同时匹配 src="file:///..." 和 url("file:///...") 和 url(file:///...)
    pattern = re.compile(r'(?:src="file:///([^"]+)"|url\(\s*["\']?file:///([^"\')]+)["\']?\s*\))')

    # 先把需要降采样的图在线程池里处理掉(PIL 解码/缩放是 CPU 密集的,
    # 放事件循环里会卡住其他命令), 再做同步的 base64 替换
    resolved: dict[str, Path] = {}
    if max_side:
        refs = {m.group(1) or m.group(2) for m in pattern.finditer(html)}
        for ref in refs:
            src = Path(ref)
            if not src.exists():
                continue
            resolved[ref] = await asyncio.to_thread(prepare_inline_asset, src, max_side)

    def repl(m: re.Match[str]) -> str:
        # group(1) 是 src 形式,group(2) 是 url() 形式
        path_str = m.group(1) or m.group(2)
        img_path = resolved.get(path_str) or Path(path_str)
        if not img_path.exists():
            return m.group(0)
        try:
            data = img_path.read_bytes()
            ext = img_path.suffix.lower().lstrip(".")
            mime = {
                "png": "image/png",
                "jpg": "image/jpeg",
                "jpeg": "image/jpeg",
                "gif": "image/gif",
                "webp": "image/webp",
            }.get(ext, "image/png")
            b64 = base64.b64encode(data).decode()
            data_uri = f"data:{mime};base64,{b64}"
            if m.group(1) is not None:
                return f'src="{data_uri}"'
            return f'url("{data_uri}")'
        except Exception as e:
            logger.warning(f"内联图片失败 {img_path}: {e}")
            return m.group(0)

    return pattern.sub(repl, html)


async def render_html_to_image(
    html_content: str,
    pool_type: str = "limited_5",
    num_items: int = 0,
    *,
    user_data_dir: Path | None = None,
    max_width: float = DEFAULT_MAX_WIDTH,
    scale: float = 2.0,
    **_kwargs: Any,
) -> bytes | None:
    """用 pytakumi 把 HTML 渲染成 PNG bytes。

    与原 Playwright 版签名兼容(接受 pool_type/num_items 等额外参数,但忽略
    高度计算 —— pytakumi 自动按内容高度出图)。

    超采样渲染:按 `max_width × scale` 的像素预算渲染,再用 PIL 缩回 max_width,
    得到更清晰的文字和图标(类似手机屏幕的高 DPI)。

    Args:
        html_content: HTML 字符串
        pool_type: 卡池类型(保留兼容,本实现不用)
        num_items: 套装数量(保留兼容,本实现不用)
        user_data_dir: 用户数据目录,用于解析 avatar.png 等本地图片
        max_width: 最终输出的显示宽度(CSS 像素)
        scale: 超采样倍数,2.0 = 2x 渲染再缩回(默认清晰)

    Returns:
        PNG 图片字节,失败返回 None
    """
    t0 = time.perf_counter()
    marks: dict[str, float] = {}

    def _mark(name: str) -> None:
        nonlocal t0
        now = time.perf_counter()
        marks[name] = now - t0
        t0 = now

    try:
        from PIL import Image

        # 1. 把相对图片路径转 file:// 绝对路径
        html = _absolutize_img_src(html_content, extra_base=user_data_dir)
        _mark("absolutize")
        # 2. 把 file:// 图片内联成 base64(pytakumi 走 data URI 最稳);
        #    尾部垫底空白:pytakumi 自适应高度偶尔裁掉最后几像素(footer 半截)
        if "</body>" in html:
            html = html.replace("</body>", '<div style="height:28px"></div></body>', 1)
        # 超大原图(静态背景 2MB JPEG)先降采样再内联, 否则 HTML 体积失控
        inline_max_side = max(INLINE_MAX_SIDE, int(max_width))
        html = await _inline_local_images(html, max_side=inline_max_side)
        _mark("inline")
        html_size = len(html) / 1024 / 1024

        # 3. 超采样渲染:max_width 是设备像素(输出图宽),CSS 布局视口由
        #    core 按 max_width/(dpi/96) 折算 —— dpi=96*scale 即可让视口保持
        #    max_width CSS px、输出放大 scale 倍(旧 htmlkit 只传大 max_width
        #    的写法在 pytakumi 下会把视口拉宽,固定宽的 body 只占画布一半)。
        #    root_max_width 显式收口根容器,兼容未按 dpr 折算宽度的旧版 pytakumi
        render_width = max_width
        image_bytes = await render_html_to_bytes(
            html,
            max_width=render_width * scale,
            dpi=96.0 * scale,
            root_max_width=render_width,
        )
        _mark("pytakumi")
        if not image_bytes:
            logger.warning("[render] pytakumi 返回空 bytes")
            return None

        # 4. 用 PIL 高质量缩回显示尺寸(LANCZOS 抗锯齿)
        hi_img = Image.open(io.BytesIO(image_bytes))
        if hi_img.mode != "RGBA":
            hi_img = hi_img.convert("RGBA")
        target_w = int(max_width)
        target_h = int(hi_img.height * (target_w / hi_img.width))
        out_img = hi_img.resize((target_w, target_h), Image.LANCZOS)
        _mark("resize")

        # 5. 输出 PNG(无损,保留清晰度)
        #    不用 optimize=True: 它会反复试多种压缩策略, 单张要 1s 以上,
        #    只换来约 5% 体积; compress_level=6 约 0.2s
        buf = io.BytesIO()
        out_img.save(buf, format="PNG", compress_level=6)
        _mark("save")

        detail = " ".join("%s=%.2fs" % (k, v) for k, v in marks.items())
        logger.info(f"[render] 耗时 {detail} html={html_size:.1f}MB 输出={len(buf.getvalue()) / 1024:.0f}KB")
        return buf.getvalue()
    except Exception as e:
        logger.exception(f"[render] pytakumi 渲染失败: {e}")
        return None
