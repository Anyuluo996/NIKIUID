"""NIKIUID schema 迁移。

旧表(继承 BaseIDModel)→ 新表(继承 User)的双通道迁移:
- exec_list.extend:核心 startup 的 trans_adapter 在插件加载"前"drain,
  本列表赶不上那一班, 留着仅兼容未来核心调整时序;
- migrate_schema():bot 连接后由插件自行重放(生产实际生效的通道)。
每条都幂等, 失败=列已存在/已拆掉/表不存在, 吞掉即可。
"""

from __future__ import annotations

from sqlalchemy import text

from gsuid_core.logger import logger
from gsuid_core.utils.database.startup import exec_list

# ── schema 迁移:旧表(继承 BaseIDModel)→ 新表(继承 User) ──
# 双通道执行(每条都幂等,失败=列已存在/已拆掉/表不存在,吞掉即可):
# - exec_list.extend:核心 startup 的 trans_adapter 在插件加载"前"drain,
#   本列表赶不上那一班,留着仅兼容未来核心调整时序;
# - migrate_schema():bot 连接后由插件自行重放(生产实际生效的通道)。
NIKI_MIGRATIONS: list[str] = [
    "CREATE INDEX IF NOT EXISTS ix_nikiuser_uid ON nikiuser (uid)",
    "CREATE INDEX IF NOT EXISTS ix_nikiuser_openid ON nikiuser (openid)",
    "CREATE INDEX IF NOT EXISTS ix_nikicredential_uid ON nikicredential (user_id)",
    # User 基类新增的列,旧表不存在,用 ALTER TABLE ADD COLUMN 补上。
    # SQLite 不支持 IF NOT EXISTS 语法给 ADD COLUMN,重复执行报错吞掉。
    "ALTER TABLE nikiuser ADD COLUMN cookie TEXT DEFAULT ''",
    "ALTER TABLE nikiuser ADD COLUMN stoken TEXT DEFAULT ''",
    "ALTER TABLE nikiuser ADD COLUMN status TEXT DEFAULT ''",
    "ALTER TABLE nikiuser ADD COLUMN push_switch INTEGER DEFAULT 0",
    "ALTER TABLE nikiuser ADD COLUMN sign_switch INTEGER DEFAULT 0",
    # 旧 token 列的数据迁移到 cookie(语义复用)
    # 仅在 cookie 为空且 token 有值时复制,避免覆盖新数据
    "UPDATE nikiuser SET cookie = token WHERE cookie = '' AND token IS NOT NULL AND token != ''",
    # 旧表 token 列 NOT NULL 且无列默认,新模型(token 是 property → cookie)的
    # INSERT 不再写该列,留着必炸 IntegrityError(wo4 旧库实爆 2026-11-21)。
    # 生产 SQLite >= 3.35 支持 DROP COLUMN;新库无此列时报错被吞掉
    "ALTER TABLE nikiuser DROP COLUMN token",
]
exec_list.extend(NIKI_MIGRATIONS)


async def migrate_schema() -> list[str]:
    """重放 NIKI_MIGRATIONS(幂等),返回实际执行成功的语句。

    本 fork 的 trans_adapter 在插件加载前就 drain exec_list,插件的迁移语句
    赶不上;因此由 __init__.py 的 on_bot_connect 钩子调用本函数重放。
    """
    from gsuid_core.utils.database import base_models

    if base_models.async_maker is None:
        return []
    applied: list[str] = []
    async with base_models.async_maker() as session:
        for stmt in NIKI_MIGRATIONS:
            try:
                await session.execute(text(stmt))
                await session.commit()
                applied.append(stmt)
            except Exception:
                await session.rollback()
    if applied:
        logger.warning(f"[NIKIUID] schema 迁移执行 {len(applied)} 条: {applied}")
    return applied
