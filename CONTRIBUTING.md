# NIKIUID 开发规范

机械可查的规则全部下沉到工具里了,本文件只保留**需要人判断**的部分。
提交前一键验证:`bash ci/run.sh`(lint + test + smoke,用法见脚本头注释)。

## 强制层(违规会直接红,不用背)

| 规则 | 执行者 |
|------|--------|
| 禁 `import logging` / `logging.getLogger`(统一 `from gsuid_core.logger import logger`) | ruff TID251(`ruff.toml`) |
| `import datetime` 禁用(用 `from datetime import ...`) | `tests/test_spec_guard.py` |
| README 命令表 / 配置表与代码零漂移 | `tests/test_spec_guard.py` |
| 单一 Jinja Environment、触发词不写死前缀、日志不裸插值敏感变量 | `tests/test_spec_guard.py` |
| 装饰器空挂、豆腐块字形、页头抽数口径、部分失败禁空结构、渲染线程卸载、登录频控 | `tests/test_deep_audit.py` |
| uid 路径穿越、脱敏、加密往返 | `tests/test_storage_security.py` 等 |
| commit 消息 `<类型>: <描述>`、禁提交手机号/密钥 | `.pre-commit-config.yaml` 钩子(`ci/hooks/`) |
| CI 镜像 core 版本与本机 HEAD 对齐 | `ci/run.sh` 启动时告警 |

## 需要人判断的规则

- **测试优先级**:计算公式与安全是 P0(直接影响用户数据和资金面),数据解析 P1,工具函数 P2。纯函数优先提取出来再测。
- **落库失败必须如实回报**:`@with_session` 抛出的异常不能吞掉说成"已保存",调用方按失败处理(见 `refresh_service.refresh_user_data` 的 `credential_saved`)。
- **旧库迁移只写 `utils/database/__init__.py` 的 `NIKI_MIGRATIONS`**(每条幂等),由 `@gss.on_bot_connect` 重放。本 fork 的 trans_adapter 先于插件加载 drain 了 `exec_list`,插件自己 `exec_list.extend` 的语句永远赶不上那一班。
- **HTTP 客户端**:长驻客户端必须走 `utils.get_api_session()` / `get_download_client()`;但短生命周期 `async with httpx.AsyncClient(...)` 是合法用法(linter 不查,靠 review 把关)。
- **符号字形**:新符号先用 `tests/test_deep_audit.py` 的探针验证再进模板(★☆✓◆ 可用,◐✦ 是豆腐块)。

## 约定

- 分支:`main` 直接推,大改动开分支。
- 提交前 `bash ci/run.sh` 全绿。
