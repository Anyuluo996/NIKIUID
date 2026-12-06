"""HTML → 图片渲染(pytakumi 实现)

调用 gsuid_core 内置的 `render_html_to_bytes`(基于 pytakumi)。

关键差异:
- 返回 bytes 而非文件路径,调用方用 `MessageSegment.image(bytes)` 发送
- pytakumi 只用显式注册的字体(gsuid_core 启动时已注册 MiSans 可变字体),
  模板里 font-family 写 "MiSans" 即可,无需 @font-face 注入
- 本地图片引用需内联成 base64 data URI(见 `_inline_local_images`)
- 布局用 flexbox(不支持 display: table / float)

事件循环约束: 渲染期间进程只靠这一个循环服务所有用户, 所以凡是「同步 IO + CPU」的
步骤(路径解析、读图 + base64、PIL 缩放、PNG 编码)一律丢线程池, 循环上只留字符串拼接。
"""

from __future__ import annotations

import io
import re
import time
import base64
import asyncio
from typing import Any
from pathlib import Path
from collections.abc import Iterable

from gsuid_core.logger import logger
from gsuid_core.utils.html_render import render_html_to_bytes

from .cache import TimedCache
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

_MIME_BY_EXT = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

# data URI 记忆缓存: 条目是单文件 base64(几 KB~几十 KB), 按 路径+mtime 失效
_DATA_URI_CACHE = TimedCache(timeout=300.0, maxsize=512)


def to_file_url(abs_path: Path) -> str:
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
                url = to_file_url(abs_path)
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
                url = to_file_url(abs_path)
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
                url = to_file_url(abs_path)
                return f'src="{url}"'
            return m.group(0)

        html = extra_re.sub(repl_extra, html)

    return html


def _load_data_uris(paths: Iterable[Path]) -> dict[str, str]:
    """读文件 + base64, 返回 {str(path): data URI}; 读不了的文件不出现在结果里。

    按 路径+mtime 记忆上次结果(模板图标跨渲染重复引用, 内容不变时免重复读盘+编码)。
    """
    out: dict[str, str] = {}
    pending: list[tuple[Path, str]] = []
    for img_path in paths:
        key = str(img_path)
        if key in out:
            continue
        try:
            mtime = img_path.stat().st_mtime_ns
        except OSError:
            continue
        cache_key = f"{key}|{mtime}"
        cached = _DATA_URI_CACHE.get(cache_key)
        if cached is not None:
            out[key] = cached
        else:
            pending.append((img_path, cache_key))
    for img_path, cache_key in pending:
        try:
            data = img_path.read_bytes()
        except Exception as e:
            logger.warning(f"内联图片失败 {img_path}: {e}")
            continue
        ext = img_path.suffix.lower().lstrip(".")
        mime = _MIME_BY_EXT.get(ext, "image/png")
        uri = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        out[str(img_path)] = uri
        _DATA_URI_CACHE.set(cache_key, uri)
    return out


async def _inline_local_images(html: str, max_side: int = 0) -> str:
    """把被引用的本地图片内联成 base64 data URI。

    pytakumi 对 file:// 的读取不可靠,base64 data URI 最稳。
    同时处理 <img src="file:///..."> 与 CSS url("file:///...")。

    max_side > 0 时, 超过该边长的原图先降采样(静态背景 2MB JPEG → ~0.5MB),
    结果走落盘缓存, 不重复消耗 CPU; 降采样是 CPU 密集的, 丢线程池避免卡事件循环。
    """
    # 同时匹配 src="file:///..." 和 url("file:///...") 和 url(file://...)
    pattern = re.compile(r'(?:src="file:///([^"]+)"|url\(\s*["\']?file:///([^"\')]+)["\']?\s*\))')

    refs = {m.group(1) or m.group(2) for m in pattern.finditer(html)}

    # 需要降采样的图各自丢线程池并发处理(PIL 解码/缩放是 CPU 密集的)
    resolved: dict[str, Path] = {}
    if max_side:
        candidates = [ref for ref in refs if Path(ref).exists()]
        prepared = await asyncio.gather(
            *(asyncio.to_thread(prepare_inline_asset, Path(ref), max_side) for ref in candidates)
        )
        resolved = dict(zip(candidates, prepared))

    # 读文件 + base64 是同步 IO/CPU: 整批放进一个线程, 同一文件只读一次
    # (模板里反复引用的星星/背景图标不再每出现一次就读一次)
    targets = {ref: resolved.get(ref) or Path(ref) for ref in refs}
    data_uris = await asyncio.to_thread(_load_data_uris, targets.values())

    def repl(m: re.Match[str]) -> str:
        # group(1) 是 src 形式,group(2) 是 url() 形式
        path_str = m.group(1) or m.group(2)
        data_uri = data_uris.get(str(targets.get(path_str)))
        if data_uri is None:
            return m.group(0)
        if m.group(1) is not None:
            return f'src="{data_uri}"'
        return f'url("{data_uri}")'

    return pattern.sub(repl, html)


def _downscale_png(image_bytes: bytes, target_w: int) -> bytes:
    """超采样图缩回显示尺寸并编码 PNG(纯 CPU, 在线程池里跑)。"""
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as src:
        hi_img = src.convert("RGBA")
        target_h = int(hi_img.height * (target_w / hi_img.width))
        out_img = hi_img.resize((target_w, target_h), Image.LANCZOS)
    buf = io.BytesIO()
    # 不用 optimize=True: 它会反复试多种压缩策略, 单张要 1s 以上,
    # 只换来约 5% 体积; compress_level=6 约 0.2s
    out_img.save(buf, format="PNG", compress_level=6)
    return buf.getvalue()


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
        # 1. 把相对图片路径转 file:// 绝对路径(逐个 resolve/exists 是同步 IO, 丢线程池)
        html = await asyncio.to_thread(_absolutize_img_src, html_content, user_data_dir)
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

        # 4+5. PIL 缩回显示尺寸(LANCZOS 抗锯齿)再编码 PNG。
        #      大图这两步要 0.3~0.5s 纯 CPU, 以前同步跑在事件循环上,
        #      期间整个 bot 的其它命令全部卡住
        result = await asyncio.to_thread(_downscale_png, image_bytes, int(max_width))
        _mark("resize+save")

        detail = " ".join("%s=%.2fs" % (k, v) for k, v in marks.items())
        logger.info(f"[render] 耗时 {detail} html={html_size:.1f}MB 输出={len(result) / 1024:.0f}KB")
        return result
    except Exception as e:
        logger.exception(f"[render] pytakumi 渲染失败: {e}")
        return None
