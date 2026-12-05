# NIKIUID

无限暖暖(Infinity Nikki)数据查询插件,适用于 [gsuid_core](https://github.com/GenshinUID/gsuid_core)。

## 功能一览

| 功能 | 说明 |
|------|------|
| **奇想手账** | 全区域探索进度(伊赞之土/心愿原野/花焰群岛/无忧岛/丹青屿)+ 共鸣统计 |
| **共鸣衣橱** | 已共鸣套装图标 + 各套装共鸣抽数,支持按星级/全部筛选 |
| **体力查询** | 活跃能量(按文档公式实时计算)、朝夕心愿(每日 04:00 重置)、美鸭梨挖掘派遣详情 |
| **日历** | 版本内容一览图片(活动日历/新套装/新玩法),自动每日抓取 |
| **卡池日程** | 进行中的共鸣卡池 + 结束倒计时 + 常驻 + 最近结束,无需登录 |
| **探索统计** | 全部地图 × 各道具的收集进度(带官方图标),西西亚奇想星/露珠分行 |
| **账号管理** | 网页短信验证登录 + 账号密码直登(仅限私聊) |
| **帮助** | PIL 渲染图片帮助页,无限暖暖主题图标 |

## 命令

所有命令支持前缀 `niki` / `nk`(另可在 WebConsole 给本插件追加自定义前缀;不开放无前缀)。

### 数据查询

| 命令 | 拼音首字母 | 英文 | 说明 |
|------|-----------|------|------|
| `卡片` | `kp` | — | 查看奇想手账(全区域探索 + 共鸣统计) |
| `抽卡` | `ck` | — | 查看共鸣衣橱(杂志名录单版面,套装图标 + 抽数) |
| `抽卡详情` | `ck详情` | — | 共鸣衣橱横幅详情(单件图标 + 抽数,每页 8 套) |
| `抽卡页面` | `ck页面` / `ck网页` | — | 生成 10 分钟有效的临时网页(全量数据 + 分享图) |
| `卡池` | `kl` | — | 共鸣卡池日程:进行中的限定卡池 + 结束倒计时 + 常驻 + 最近结束(**无需登录**);`nk卡池 往期` 看历史卡池 |
| `探索` | `ts` | — | 全部地图各道具收集进度+官方图标(奇想星/露珠/柱/画轴/气球/结晶/气泡/凝珠/玉琚/玉魄/华灯/金铃/宝箱/阅读物/世界巡游),西西亚奇想星/露珠分行展示 |
| `祝福闪光` | `闪光` / `zhsg` | — | 祝福闪光配色收集矩阵(每页 11 套,`nk闪光3` 翻页) |
| `下载资源` | `xzzy` | — | 预热渲染素材(首次全量需几分钟,完成后通知) |
| `体力` | `tl` | `stamina` / `energy` | 查询活跃能量/朝夕心愿/派遣任务(实时) |
| `日历` | `rl` | `calendar` | 查看最新版本内容一览图片 |
| `刷新` | `sx` | `sync` | 重新拉取奇想手账数据 |

**抽卡参数**(可组合):`全`(含未抽取的全部套装) / `5` `五星`(默认,含星冕) / `8` `星冕`(星冕池) / `4` `四星` / `第2页` `p2`(详情翻页)。示例:`nk抽卡4`、`nk抽卡全`、`nk抽卡详情第2页`

**日历参数**:`nk日历`(最新版本) / `nk日历 2.7`(指定版本) / `nk日历列表`(可用版本列表)

### 账号管理

| 命令 | 拼音首字母 | 说明 |
|------|-----------|------|
| `登录` | `dl` | 获取网页登录链接(短信验证,群聊/私聊均可) |
| `登录 账号,密码` | — | 账号密码直登(**仅限私聊**,群聊会被拒绝);分隔符后的内容整体作为密码,密码可含空格/逗号 |
| `退出登录` | `tcdl` / `dc` | 清除当前激活账号 |
| `全部登出` | `qbdc` | 清除全部账号 |

### 其他

| 命令 | 拼音首字母 | 说明 |
|------|-----------|------|
| `帮助` | `bz` | 查看帮助图片 |

## 渲染

- **卡片**(体力/手账/衣橱):gsuid_core 渲染层 pytakumi + 2x 超采样清晰输出,MiSans 字体由 core 启动时注册(无需安装系统字体);缩放与编码在线程池执行,不阻塞事件循环
- **帮助**:PIL 渲染,gsuid_core 帮助框架 + 无限暖暖主题图标素材
- **日历**:从 [NIKIUID-calendar](https://cnb.cool/anyuluo/NIKIUID-calendar) 仓库拉取原图(CNB 分发,中国直连)

## 数据源

| 数据 | 来源 | 说明 |
|------|------|------|
| 奇想手账/共鸣/体力 | MYL `note/book/info` API | Snappy 压缩,`info_from_gm` 含 45+ 字段 |
| 体力实时值 | 前端公式计算 | `min(energy + (now-timestamp)/300, 350)`,5 分钟回复 1 点 |
| 派遣任务 | `info_from_gm.dispatch` | 总时长 20 小时,按 `start_time` 计算剩余 |
| 朝夕心愿 | `info_from_gm.daily_task` | 每日 04:00(北京时间)重置显示 |
| 卡池日程 | MYL `main/suit/list` API | 全服一致的配置,**不需要登录态**;每个套装自带卡池起止时间戳 |
| 探索统计 | 大地图点位 API + `map/user/info` | 点位四件套免登录(按 6 小时缓存),已收集需登录态;额度=大地图点位数(含室内关卡合并),西西亚分子走手账缓存 |
| 日历图片 | [NIKIUID-calendar](https://cnb.cool/anyuluo/NIKIUID-calendar) | GitHub Actions / CNB 流水线每日自动爬取官网 |

## 配置项

所有配置在 gsuid_core WebConsole 可视化编辑:

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `NikiLoginTransport` | `local` | 登录接入方式:`local` = Core 进程内嵌登录;`http_poll` / `sse` / `ws` = 走外置 niki-login 服务(Core 无需公网暴露) |
| `NikiLoginUrl` | `""` | local 模式:登录页对外域名,留空则用 Core 的 HOST/PORT 拼接(监听 `0.0.0.0` 时拼不出来,拒绝生成链接);外置模式:必填 niki-login 服务 base URL |
| `NikiLoginSecret` | `""` | 外置模式下与 niki-login 服务的 SHARED_SECRET 一致(HMAC 校验),留空则不签名 |
| `NikiGachaUrl` | `""` | 抽卡页面链接的对外域名,留空沿用 `NikiLoginUrl`;外置登录模式下需单独填 Core 的对外域名 |
| `NikiLoginTTL` | `600` | 登录会话存活秒数,上限 3600 |
| `NikiLoginAutoRefresh` | `True` | 登录后自动拉取奇想手账数据 |
| `NikiLoginForward` | `False` | 登录链接用合并转发发送(规避部分平台链接风控) |
| `NikiRenderScale` | `800.0` | 卡片渲染缩放(影响清晰度和宽度,400~1600) |

配置定义见 [`niki_config/config_default.py`](NIKIUID/niki_config/config_default.py)。

## 安装

```bash
cd gsuid_core/gsuid_core/plugins
git clone https://github.com/Anyuluo996/NIKIUID.git
```

### 依赖

运行库基本由 gsuid_core 自带(`aiohttp` / `Pillow` / `sqlmodel` / `jinja2`),**但有两个要自己装**:

- `python-snappy` — API 响应解压。gsuid_core **不内置**这个包;缺了它 `note/book/info` 解不开,
  共鸣抽数、已共鸣套装、实时体力全部拿不到(插件加载时会在日志里警告)。
- `pycryptodome` — 登录协议加解密 + 凭证 AES-256-GCM 存储。

```bash
# 在 gsuid_core 的运行环境里(容器内则先 docker exec 进去)
pip install python-snappy pycryptodome
```

字体(`MiSans`)复用 gsuid_core 自带文件,不重复发布。

## 登录接口防滥用

任何人发 `nk登录` 都能拿到一个合法的网页登录会话,所以网页接口自带频控(按会话 + 按聊天用户每小时计):

- 发短信:同一会话间隔 ≥ 60 秒、最多 5 条;同一用户每小时最多 10 条;一个会话只服务一个手机号
- 验证码 / 密码错误:同一会话最多 5 次;同一用户每小时各最多 20 次(私聊直登与自动登录共用密码配额)

触发限制时页面会给出原因,重新发送 `nk登录` 可获得新会话(用户级小时配额不随会话重置)。

## WebConsole 管理后台

在 gsuid_core WebConsole 的「无限暖暖暖用户管理」页面可:
- 查看所有绑定用户
- 查看/编辑 token、昵称、等级等字段
- 删除失效账号

## 日历仓库

日历图片由独立仓库维护,每日自动更新:

- **CNB**(中国直连): https://cnb.cool/anyuluo/NIKIUID-calendar
- **GitHub**(备份): https://github.com/Anyuluo996/NIKIUID-calendar

仓库内含:
- `crawler/crawl.py` — 官网新闻爬虫
- `.github/workflows/crawl.yml` — GitHub Actions 定时流水线
- `.cnb.yml` — CNB 定时流水线
- `manifest.json` — 版本元数据清单
- `images/{版本号}/` — 按版本分目录的图片

## 致谢

- [NTEUID](https://github.com/tyql688/NTEUID) — 数据库基类、登录链路、帮助框架参考
- [gsuid_core](https://github.com/Genshin-bots/gsuid-core) — 插件运行平台
