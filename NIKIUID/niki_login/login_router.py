"""登录页 FastAPI 路由。

参考 NTEUID/nte_login/login_router.py,在 gsuid_core 全局 app 上注册路由。
模块被 import 时(由 niki_login/__init__.py 的副作用 import 触发),
装饰器执行,路由自动注册。
"""

from __future__ import annotations

import re
from dataclasses import asdict

from fastapi import Request
from pydantic import Field, BaseModel
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from gsuid_core.logger import logger
from gsuid_core.web_app import app

from ..utils.msgs import LoginMsg
from .login_service import (
    LOGIN_CACHE,
    LoginState,
    LoginResult,
    perform_login,
    send_login_sms,
    perform_login_password,
)
from ..utils.resource.RESOURCE_PATH import NIKI_TEMPLATES

_MOBILE_RE = re.compile(r"^1\d{10}$")
_CODE_RE = re.compile(r"^\d{4,8}$")

# 登录页/状态接口都带会话 token, 一律不许浏览器或中间缓存留存
_NO_STORE = {"Cache-Control": "no-store"}


def _json(result: LoginResult) -> JSONResponse:
    return JSONResponse(asdict(result), status_code=200 if result.ok else 400, headers=_NO_STORE)


def _login_user_id(auth_token: str) -> str:
    state: LoginState | None = LOGIN_CACHE.get(auth_token)
    return state.user_id if state else "unknown"


class _SendSmsPayload(BaseModel):
    # 长度上限: 超长 payload 不进日志/加密/转发链路
    auth: str = Field(max_length=64)
    mobile: str = Field(max_length=20)


class _LoginPayload(BaseModel):
    auth: str = Field(max_length=64)
    mobile: str = Field(max_length=20)
    code: str = Field(max_length=16)


class _PasswordLoginPayload(BaseModel):
    auth: str = Field(max_length=64)
    account: str = Field(max_length=128)
    password: str = Field(max_length=128)
    remember: bool = False


@app.get("/niki/i/{auth_token}")
async def niki_login_page(auth_token: str) -> HTMLResponse:
    """登录页:校验 auth token 有效后渲染 login.html。"""
    state: LoginState | None = LOGIN_CACHE.get(auth_token)
    if not state:
        return HTMLResponse(LoginMsg.link_expired(), status_code=404, headers=_NO_STORE)
    # 已登录或数据刷新中:直接去完成页,由页面轮询真实终态,
    # 不再渲染登录表单(重提交只会命中幂等分支)
    if state.ok or state.status == "refreshing":
        return RedirectResponse(f"/niki/done?auth={auth_token}", status_code=303)
    return HTMLResponse(
        NIKI_TEMPLATES.get_template("login.html").render(
            auth=auth_token,
            user_id=state.user_id,
            msg={
                "smsSent": LoginMsg.SMS_SENT,
                "smsSendFailed": LoginMsg.SMS_SEND_FAILED,
                "loginSuccess": LoginMsg.SMS_VERIFIED,
                "loginFailed": LoginMsg.USER_CENTER_LOGIN_FAILED,
            },
        ),
        headers=_NO_STORE,
    )


@app.get("/niki/done")
async def niki_login_done(request: Request) -> HTMLResponse:
    """登录完成页。

    带 auth 参数时由页面轮询 /niki/status/{auth} 展示真实登录结果
    (perform_login 在短信验证通过后立即返回,数据刷新在后台进行);
    不带参数时为静态完成页(兼容旧链接)。
    """
    auth_token = request.query_params.get("auth", "")
    return HTMLResponse(NIKI_TEMPLATES.get_template("done.html").render(auth=auth_token), headers=_NO_STORE)


@app.post("/niki/sendSmsCode")
async def niki_send_sms(payload: _SendSmsPayload, _request: Request) -> JSONResponse:
    """网页侧:发送短信验证码。"""
    if not _MOBILE_RE.match(payload.mobile):
        return _json(LoginResult.fail(LoginMsg.MOBILE_INVALID))

    try:
        return _json(await send_login_sms(payload.auth, payload.mobile))
    except Exception as error:
        logger.warning(f"[niki登录] 短信下发失败 user_id={_login_user_id(payload.auth)}: {error!r}")
        return _json(LoginResult.fail(LoginMsg.SMS_SEND_FAILED))


@app.post("/niki/login")
async def niki_perform_login(payload: _LoginPayload, _request: Request) -> JSONResponse:
    """网页侧:提交验证码完成登录。"""
    if not _MOBILE_RE.match(payload.mobile):
        return _json(LoginResult.fail(LoginMsg.MOBILE_INVALID))
    if not _CODE_RE.match(payload.code):
        return _json(LoginResult.fail(LoginMsg.CODE_INVALID))

    try:
        return _json(await perform_login(payload.auth, payload.mobile, payload.code))
    except Exception as error:
        logger.warning(f"[niki登录] 登录失败 user_id={_login_user_id(payload.auth)}: {error!r}")
        return _json(LoginResult.fail(LoginMsg.SMS_LOGIN_FAILED))


@app.post("/niki/loginPassword")
async def niki_perform_login_password(payload: _PasswordLoginPayload, _request: Request) -> JSONResponse:
    """网页侧:账号密码登录(remember=true 时保存凭证供自动登录)。"""
    account = payload.account.strip()
    # 密码不做 strip:游戏密码可能包含首尾空格,剥掉会永远登不上
    password = payload.password
    if not account or len(account) < 4:
        return _json(LoginResult.fail("请输入正确的账号(手机号/邮箱)"))
    if not password:
        return _json(LoginResult.fail("请输入密码"))

    try:
        return _json(await perform_login_password(payload.auth, account, password, payload.remember))
    except Exception as error:
        logger.warning(f"[niki登录] 密码登录失败 user_id={_login_user_id(payload.auth)}: {error!r}")
        return _json(LoginResult.fail(LoginMsg.USER_CENTER_LOGIN_FAILED))


@app.get("/niki/status/{auth_token}")
async def niki_login_status(auth_token: str) -> JSONResponse:
    """查询登录状态(完成页轮询用)。"""
    state: LoginState | None = LOGIN_CACHE.get(auth_token)
    if not state:
        return JSONResponse({"status": "expired"}, headers=_NO_STORE)
    return JSONResponse(
        {
            "status": state.status,
            "ok": state.ok,
            "msg": state.msg,
            # 刷新结果(success 时):含 nickname/level/message,
            # message 非空表示凭证已保存但数据刷新失败
            "result": state.result or {},
        },
        headers=_NO_STORE,
    )
