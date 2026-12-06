"""用户数据目录布局(单点定义)。

USER_DATA_PATH 下的全部子目录在这里集中声明, 各模块按需 import ——
同一目录不再出现两个定义点(此前 refresh_service.IMAGES_DIR 与
render_wardrobe_card.SUITS_DIR 各写一份 "suits")。
目录名只增不改: 改名会让老用户已下载的资产全部失效。
"""

from __future__ import annotations

from .resource.RESOURCE_PATH import USER_DATA_PATH

# 原图缓存(按远程 URL 的文件名落盘)
SUITS_DIR = USER_DATA_PATH / "suits"  # 套装预览原图
CLOTHS_DIR = USER_DATA_PATH / "cloths"  # 单件图标原图
BLESSING_ASSETS_DIR = USER_DATA_PATH / "blessing"  # 祝福闪光图标
EXPLORE_ICON_DIR = USER_DATA_PATH / "explore_icons"  # 探索地区/道具图标
CALENDAR_CACHE_DIR = USER_DATA_PATH / "calendar"  # 日历 manifest 等缓存

# 派生压缩资产(转换结果, 与原图分目录)
WEBP_SUITS_DIR = USER_DATA_PATH / "webp" / "suits"  # 网页链路 256px
WEBP_CLOTHS_DIR = USER_DATA_PATH / "webp" / "cloths"
THUMB_SUITS_DIR = USER_DATA_PATH / "thumbs" / "suits"  # 渲染链路 320px
THUMB_CLOTHS_DIR = USER_DATA_PATH / "thumbs" / "cloths"  # 渲染链路 160px
EXPLORE_ICON_THUMB_DIR = USER_DATA_PATH / "explore_icons_thumb"  # 探索 64px 圆片

# 渲染内联资产缓存(超大图降采样结果)
RENDER_ASSET_CACHE_DIR = USER_DATA_PATH / "render_cache"
