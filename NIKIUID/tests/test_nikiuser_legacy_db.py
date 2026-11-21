"""NikiUser 旧库迁移回归测试。

历史事故(wo4 2026-11-21): 旧版模型建的 nikiuser 表带 token VARCHAR NOT NULL
且无列默认;重构后 token 变 property(落 cookie),INSERT 不再写该列,
登录落库直接 IntegrityError,而全新库建表无此列、常规 mock/新库测试全绿。
本文件按 wo4 真实旧表结构建库 → 跑 startup exec_list 迁移 → 真实 INSERT。
"""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import text, create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gsuid_core.utils.database import base_models
from gsuid_core.utils.database.startup import exec_list
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.database import NikiUser

# wo4 旧表结构(PRAGMA table_info 实录,去掉迁移后 ADD COLUMN 的 5 列)
LEGACY_DDL = """
CREATE TABLE nikiuser (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id VARCHAR NOT NULL,
    bot_id VARCHAR NOT NULL,
    uid VARCHAR NOT NULL,
    openid VARCHAR NOT NULL,
    token VARCHAR NOT NULL,
    nickname VARCHAR NOT NULL,
    level INTEGER NOT NULL,
    device_id VARCHAR NOT NULL,
    client_id INTEGER NOT NULL,
    area_id INTEGER NOT NULL,
    updated_at DATETIME NOT NULL
)
"""


async def _run_exec_list() -> None:
    """复刻 gsuid_core startup.py:262 的逐条执行(失败吞掉不中断)。"""
    async with base_models.async_maker() as session:  # type: ignore[misc]
        for _t in exec_list:
            try:
                await session.execute(text(_t))
                await session.commit()
            except:  # noqa: E722
                pass


@pytest.fixture()
def legacy_db(tmp_path: Path, monkeypatch) -> Path:
    """旧结构 nikiuser 表 + 一行 legacy 数据,再跑一遍 exec_list 迁移。"""
    db = tmp_path / "legacy.db"
    sync_engine = create_engine(f"sqlite:///{db.as_posix()}")
    with sync_engine.begin() as conn:
        conn.execute(text(LEGACY_DDL))
        conn.execute(
            text(
                "INSERT INTO nikiuser (user_id, bot_id, uid, openid, token, "
                "nickname, level, device_id, client_id, area_id, updated_at) "
                "VALUES ('u1', 'onebot', '1001', 'oid_legacy', 'legacy_token', "
                "'旧名字', 10, '', 1106, 1, '2026-01-01 00:00:00')"
            )
        )
    sync_engine.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    monkeypatch.setattr(
        base_models,
        "async_maker",
        async_sessionmaker(engine, expire_on_commit=False),
    )
    asyncio.run(_run_exec_list())
    return db


class TestLegacyTokenMigration:
    def test_token_column_dropped_and_data_migrated(self, legacy_db: Path):
        """迁移后 token 列必须消失,旧 token 数据迁入 cookie。"""
        sync_engine = create_engine(f"sqlite:///{legacy_db.as_posix()}")
        with sync_engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(nikiuser)"))]
            assert "token" not in cols, "旧 token 列未拆掉,INSERT 仍会炸"
            assert "cookie" in cols
            legacy_cookie = conn.execute(text("SELECT cookie FROM nikiuser WHERE openid = 'oid_legacy'")).scalar()
        sync_engine.dispose()
        assert legacy_cookie == "legacy_token"

    def test_save_token_real_insert(self, legacy_db: Path):
        """迁移后的旧库上 save_token 必须能真实 INSERT(wo4 实爆路径)。"""
        row = asyncio.run(
            NikiUser.save_token(
                user_id="u1",
                bot_id="onebot",
                openid="oid_new",
                token="tok_new",
                uid="1002",
                nickname="新名字",
                level=20,
            )
        )
        assert row.id is not None
        assert row.token == "tok_new"

        active = asyncio.run(NikiUser.get_active(user_id="u1", bot_id="onebot"))
        assert active is not None
        # updated_at 更新的新账号优先于旧行
        assert active.openid == "oid_new"

    def test_upsert_on_legacy_row(self, legacy_db: Path):
        """同 openid 再登录应走 UPDATE,不炸不增行。"""
        for tok in ("tok_a", "tok_b"):
            asyncio.run(
                NikiUser.save_token(
                    user_id="u1",
                    bot_id="onebot",
                    openid="oid_legacy",
                    token=tok,
                )
            )
        rows = asyncio.run(NikiUser.list_accounts(user_id="u1", bot_id="onebot"))
        legacy_rows = [r for r in rows if r.openid == "oid_legacy"]
        assert len(legacy_rows) == 1
        assert legacy_rows[0].token == "tok_b"
