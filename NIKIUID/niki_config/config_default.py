"""NIKIUID 配置项默认值声明。

参考 NTEUID/nte_config/config_default.py 的模式:
- 每个配置项用一个 GsXxxConfig 实例声明 title/desc/data 等元信息
- StringConfig 在 niki_config.py 里实例化,WebConsole 自动读取这些元信息
"""

from __future__ import annotations

from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsFloatConfig,
)

CONFIG_DEFAULT: dict[str, GSC] = {
    "NikiLoginUrl": GsStrConfig(
        "登录页面URL",
        "local 模式:登录页对外域名,留空则用 Core 的 HOST/PORT 拼接(Core 监听 0.0.0.0 时拼不出来,拒绝生成链接);"
        "外置模式(http_poll/sse/ws):必填 niki-login 服务的 base URL,需带 http(s)://",
        "",
    ),
    "NikiLoginTransport": GsStrConfig(
        "登录接入方式",
        "local = Core 进程内嵌登录;http_poll / sse / ws = 走外置 niki-login 服务(Core 无需公网暴露)",
        "local",
        options=["local", "http_poll", "sse", "ws"],
    ),
    "NikiLoginSecret": GsStrConfig(
        "外置登录共享密钥",
        "外置模式下与 niki-login 服务的 SHARED_SECRET 一致;HMAC 校验 start/listen 请求,留空则不签名(公网部署不建议)",
        "",
    ),
    "NikiGachaUrl": GsStrConfig(
        "抽卡页面URL(可选)",
        "nk抽卡页面链接的对外域名,留空则沿用「登录页面URL」。"
        "外置登录模式下登录域名指向 niki-login 服务(不代理抽卡页),此时需单独填 Core 的对外域名",
        "",
    ),
    "NikiLoginTTL": GsIntConfig(
        "登录会话存活秒数",
        "用户收到链接后多久内必须完成登录,超时通知「登录超时」并清理;最大 3600。外置模式下同时约束插件侧监听时长,"
        "需不小于 niki-login 服务的 SESSION_TTL_S(默认 600),否则用户还没登完插件侧就放弃了",
        600,
        max_value=3600,
    ),
    "NikiLoginAutoRefresh": GsBoolConfig(
        "登录后自动刷新数据",
        "登录成功后自动拉取奇想手账数据;关闭则只保存凭证,需手动发「niki刷新」",
        True,
    ),
    "NikiLoginForward": GsBoolConfig(
        "登录链接用合并转发发送",
        "开启后把登录链接包在合并转发消息里,避免部分平台链接风控",
        False,
    ),
    "NikiRenderScale": GsFloatConfig(
        "卡片渲染缩放",
        "渲染时的 max_width 像素值,影响卡片清晰度和宽度",
        800.0,
        min_value=400.0,
        max_value=1600.0,
    ),
}
