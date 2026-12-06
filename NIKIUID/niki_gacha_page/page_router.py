"""抽卡页面: gsuid_core 内置 FastAPI 路由 + 临时 token 缓存。

参考 XutheringWavesUID wutheringwaves_gachalog/web_view.py 的本地模式与
ww-login /waves/gacha 协议(数据带 TTL, 资产固定路径长缓存):

- 命令 nk抽卡页面 → 构建 payload → PAGE_CACHE(600s) → 返回 /niki/gacha/{token}
- GET /niki/gacha/{token}                页面(no-store)
- GET /niki/gacha/{token}/data           全量抽取数据(no-store, gzip 协商)
- GET /niki/gacha/{token}/suit/{id}      未抽取套装逐件明细(no-store, 惰性下发)
- GET /niki/gacha/asset/cloth/{fname}    单件图标(128px, 固定路径, max-age 7 天)
- GET /niki/gacha/asset/suit/{fname}     套装预览(192px, 固定路径, max-age 7 天)
- GET /niki/gacha/asset/icon/{fname}     星级等模板内置图标(随插件分发, max-age 7 天)
- GET /niki/gacha/asset/avatar/{uid}.png 用户头像(max-age 1 天)

静态资产按内容文件名固定路径, 跨 token / 跨用户可命中浏览器与反代缓存;
页面与数据仅 10 分钟有效, 与登录链接口径一致。资产名带尺寸段(xxx_128.webp),
换缩档不撞旧缓存。

页面图标一律走 WebP 压缩缓存(image_service): 原图最大 7.8MB,
页面显示只有 64~118px, 全量 PNG 会打穿反代/CDN 回源; .png 请求
仍回原图目录(兼容已缓存的旧页面)。
"""

from __future__ import annotations

import gzip
import json
import base64
import asyncio
import secrets
from typing import Any, Callable
from pathlib import Path

from fastapi import Request
from starlette.responses import Response, HTMLResponse, JSONResponse

from gsuid_core.logger import logger
from gsuid_core.web_app import app

from . import (
    assets,  # noqa: F401  副作用: 注册资产路由
    external_push,
)
from .state import _PAGE_CACHE, _WIRE_CACHE, _SHELL_CACHE, _DETAIL_CACHE, GACHA_PAGE_TTL
from .assets import _safe_fname
from .payload import build_page_payload
from ..niki_login.transport import TransportError
from ..niki_config.niki_config import NikiConfig
from ..niki_login.login_service import LoginUrlUnavailable, _login_page_url
from ..utils.resource.RESOURCE_PATH import NIKI_TEMPLATES, USER_DATA_PATH

__all__ = [
    "GACHA_PAGE_TTL",
    "_PAGE_CACHE",
    "_safe_fname",
    "build_page_payload",
    "create_gacha_page",
    "niki_gacha_page_data",
    "niki_gacha_page_index",
    "niki_gacha_page_suit",
]


async def _gacha_page_url() -> str:
    """本地模式抽卡页面对外地址:优先 NikiGachaUrl,留空沿用登录页 URL。"""
    url = str(NikiConfig.get_config("NikiGachaUrl").data).strip()
    if url:
        # 配了尾斜杠会拼出 //niki/gacha/... (路由 404),统一去掉
        url = url if url.startswith(("http://", "https://")) else f"https://{url}"
        return url.rstrip("/")
    return await _login_page_url()


def _external_transport() -> bool:
    """是否走外置 niki-login(http_poll / sse / ws)。"""
    return str(NikiConfig.get_config("NikiLoginTransport").data).strip() not in {"", "local"}


async def _create_gacha_page_external(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
) -> tuple[bool, str]:
    """外置模式:payload + 资产清单 + 头像推给 niki-login,链接统一无实例前缀。

    bot 侧不下载/转换/上传任何资产文件:payload 用相对资产 URL,
    清单(key → 官方 CDN 源 URL)随 push 带上,缺失项由服务端后台自拉取转 webp。
    """
    base_url = str(NikiConfig.get_config("NikiLoginUrl").data).strip()
    if not base_url:
        return False, "抽卡页面生成失败：外置模式下需配置「登录页面URL」(niki-login 服务地址)，请管理员填写后重试"

    sources: dict[str, str] = {}
    details: dict[str, list[dict[str, Any]]] = {}
    try:
        payload = await build_page_payload(
            data, login_info, get_user_dir_fn, "", preheat=False, collect_sources=sources, collect_details=details
        )
    except Exception as e:
        logger.exception(f"[niki抽卡页面] 生成失败: {e}")
        return False, "抽卡页面生成失败, 请稍后再试"
    if payload is None:
        return False, "暂无套装数据可展示, 请先发送 nk刷新 更新数据"

    # 头像: 用户数据目录里的单个小文件, 直传字节(服务端无从拉取)
    avatar_b64 = ""
    uid = str((payload.get("base", {}) or {}).get("uid", "") or "")
    if uid.isdigit():
        avatar_file = USER_DATA_PATH / uid / "avatar.png"
        if avatar_file.is_file():
            avatar_b64 = base64.b64encode(await asyncio.to_thread(avatar_file.read_bytes)).decode()

    token = secrets.token_urlsafe(16)
    try:
        pull_queued = await external_push.push_page(
            base_url, token, payload, sources=sources, avatar_b64=avatar_b64, details=details
        )
    except TransportError as e:
        logger.warning(f"[niki抽卡页面] 外置推送失败: {e}")
        return False, "抽卡页面服务暂不可用, 请稍后再试"
    if pull_queued:
        logger.info(f"[niki抽卡页面] 服务端待自拉取资产 {pull_queued} 个(token={token[:6]}***)")

    url = f"{base_url.rstrip('/')}/niki/gacha/{token}"
    logger.info(f"[niki抽卡页面] 已推送 token={token[:6]}*** pools={len(payload['pools'])}")
    return True, (
        f"抽卡页面已生成(10分钟内有效):\n{url}\n"
        "网页内可按卡池分栏、状态筛选、多维度排序、弹窗查看单件明细并导出衣橱分享图"
    )


async def _create_local_page_token(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
    log_tag: str,
) -> tuple[bool, tuple[str, str, int] | str]:
    """构建本地临时页面 payload 并缓存 token, 返回 (True, (base_url, token, pool_count)) 或 (False, err_msg)。"""
    details: dict[str, list[dict[str, Any]]] = {}
    try:
        base_url = (await _gacha_page_url()).rstrip("/")
        payload = await build_page_payload(data, login_info, get_user_dir_fn, base_url, collect_details=details)
    except LoginUrlUnavailable:
        # 抽卡页面和登录页共用同一个对外地址, 没配就都不生成
        return False, "抽卡页面生成失败：插件未配置「登录页面URL」，请管理员在 Core 控制台 NIKIUID 配置里填写后重试"
    except Exception as e:
        logger.exception(f"[{log_tag}] 生成失败: {e}")
        return False, "抽卡页面生成失败, 请稍后再试"

    if payload is None:
        return False, "暂无套装数据可展示, 请先发送 nk刷新 更新数据"

    token = secrets.token_urlsafe(16)
    _PAGE_CACHE.set(token, payload)
    _DETAIL_CACHE.set(token, details)
    return True, (base_url, token, len(payload["pools"]))


async def create_gacha_page(
    data: dict,
    login_info: dict | None,
    get_user_dir_fn: Callable[[str], Any],
) -> tuple[bool, str]:
    """生成临时页面: 外置模式推共享服务, 本地模式走 Core 路由。"""
    if _external_transport():
        return await _create_gacha_page_external(data, login_info, get_user_dir_fn)

    ok, res = await _create_local_page_token(data, login_info, get_user_dir_fn, "niki抽卡页面")
    if not ok:
        return False, str(res)
    base_url, token, pool_count = res  # type: ignore[misc]
    url = f"{base_url}/niki/gacha/{token}"
    logger.info(f"[niki抽卡页面] 已生成 token={token[:6]}*** pools={pool_count}")
    return True, (
        f"抽卡页面已生成(10分钟内有效):\n{url}\n"
        "网页内可按卡池分栏、状态筛选、多维度排序、弹窗查看单件明细并导出衣橱分享图"
    )


# ----------------------------- 路由 -----------------------------

_EXPIRED_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>页面已过期</title>
<style>
html,body{height:100%;margin:0;background:#efeadb;color:#2e2a22;
font-family:"Noto Serif SC","Source Han Serif SC","STSong","SimSun",serif;
display:flex;align-items:center;justify-content:center;}
.box{padding:34px 40px;border:1px solid #d9cfb4;background:#f9f6ec;max-width:420px;text-align:center;}
h1{font-size:20px;margin:0 0 10px;letter-spacing:4px;}
p{font-size:13px;color:#9a8c6a;line-height:1.8;margin:6px 0;}
code{background:#ece5d2;padding:2px 8px;border-radius:4px;}
</style></head>
<body><div class="box"><h1>页面已过期或不存在</h1>
<p>抽卡页面链接仅在 10 分钟内有效。</p>
<p>请重新发送 <code>nk抽卡页面</code> 获取新链接。</p></div></body></html>"""


_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}


def _json_maybe_gzip(request: Request, payload: dict, wire_key: str | None = None) -> Response:
    """JSON 紧凑序列化 + 按协商压缩; 只作用于 /data 类大响应, 不动全局中间件。

    wire_key 非空时, 序列化/压缩结果按 key 复用(payload 不可变, 每视图重算纯属浪费)。
    """
    if wire_key is not None:
        want_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
        cached = _WIRE_CACHE.get(f"{wire_key}:{'gz' if want_gzip else 'raw'}")
        if cached is not None:
            headers = dict(_NO_STORE_HEADERS)
            if want_gzip:
                headers["Content-Encoding"] = "gzip"
            return Response(cached, media_type="application/json", headers=headers)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = dict(_NO_STORE_HEADERS)
    if len(body) > 1024 and "gzip" in request.headers.get("accept-encoding", "").lower():
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    if wire_key is not None:
        _WIRE_CACHE.set(f"{wire_key}:{'gz' if headers.get('Content-Encoding') else 'raw'}", body)
    return Response(body, media_type="application/json", headers=headers)


@app.get("/niki/gacha/{token}/data")
async def niki_gacha_page_data(token: str, request: Request):
    """网页拉取全量抽取数据(no-store 头; 服务端序列化+gzip 按 token 复用)。"""
    payload = _PAGE_CACHE.get(token)
    if payload is None:
        return JSONResponse(
            {"error": "expired"},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    return _json_maybe_gzip(request, payload, wire_key=token)


@app.get("/niki/gacha/{token}/suit/{sid}")
async def niki_gacha_page_suit(token: str, sid: str, request: Request):
    """未抽取套装的逐件明细(payload 里省略, 按需下发)。"""
    if not sid.isdigit() or _PAGE_CACHE.get(token) is None:
        return JSONResponse({"error": "expired"}, status_code=404, headers={"Cache-Control": "no-store"})
    cloths = (_DETAIL_CACHE.get(token) or {}).get(sid)
    if cloths is None:
        return JSONResponse({"error": "not_found"}, status_code=404, headers={"Cache-Control": "no-store"})
    return _json_maybe_gzip(request, {"cloths": cloths})


def _render_cached_page(token: str, template_name: str, log_tag: str) -> HTMLResponse:
    """按 token 渲染缓存页面(过期返回 _EXPIRED_HTML, 禁止缓存)。

    页壳模板不含任何上下文变量, 输出与 token 无关 —— 按模板 mtime 复用渲染结果。
    """
    if _PAGE_CACHE.get(token) is None:
        return HTMLResponse(_EXPIRED_HTML, headers={"Cache-Control": "no-store"})
    try:
        tpl = NIKI_TEMPLATES.get_template(template_name)
        mtime = Path(tpl.filename).stat().st_mtime
        cached = _SHELL_CACHE.get(template_name)
        if cached is None or cached[0] != mtime:
            cached = (mtime, tpl.render())
            _SHELL_CACHE[template_name] = cached
        html = cached[1]
    except Exception as e:
        logger.exception(f"[{log_tag}] 模板渲染失败: {e}")
        return HTMLResponse("<h1>template error</h1>", status_code=500)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/niki/gacha/{token}", response_class=HTMLResponse)
async def niki_gacha_page_index(token: str):
    """抽卡页面(含一次性 token, 禁止缓存)。"""
    return _render_cached_page(token, "niki_gacha_page_prism.html", "niki抽卡页面")
