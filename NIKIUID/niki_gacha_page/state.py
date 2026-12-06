"""抽卡页面共享状态: TTL 与四类内存缓存 + 页面图标缩档。

页面 token 的生命周期状态单独成模块, payload 构建(读缩档常量)与
路由层(读写缓存)都只依赖这里, 避免互相 import 成环。
"""

from __future__ import annotations

from ..utils.cache import TimedCache

GACHA_PAGE_TTL = 600  # 10 分钟, 与登录链接一致

_PAGE_CACHE = TimedCache(timeout=GACHA_PAGE_TTL, maxsize=500)
_DETAIL_CACHE = TimedCache(timeout=GACHA_PAGE_TTL, maxsize=500)
# "{token}:gz"/"{token}:raw" → 序列化(+gzip)好的 /data 响应体。
# payload 在 token 生命周期内不可变, 序列化与压缩只算一次。
_WIRE_CACHE = TimedCache(timeout=GACHA_PAGE_TTL, maxsize=1000)
# 模板名 → (模板 mtime, 渲染好的静态页壳 HTML); mtime 变了(开发期改模板)自动重渲染。
_SHELL_CACHE: dict[str, tuple[float, str]] = {}

# 页面图标缩档: 显示最大 54px(@2x=108px), 128/192 足够, 比 256px 档小约 3 倍
PAGE_CLOTH_MAX_SIDE = 128
PAGE_SUIT_MAX_SIDE = 192
