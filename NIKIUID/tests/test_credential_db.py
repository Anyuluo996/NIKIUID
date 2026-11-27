"""NikiCredential 真实落库回归测试。

历史事故: User 基类的 cookie 列 NOT NULL 且无列默认, INSERT 未带
直接 IntegrityError, 而登录侧吞掉异常导致常规 mock 测试全绿。
本文件用临时 sqlite 引擎注入 base_models.async_maker, 走真实 INSERT。
"""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gsuid_core.utils.database import base_models
from gsuid_core.plugins.NIKIUID.NIKIUID.utils.database import NikiUser, NikiCredential


@pytest.fixture()
def cred_db(tmp_path: Path, monkeypatch) -> None:
    """临时 sqlite 库 + 仅建 niki 表, 替换核心全局会话工厂。"""
    db = tmp_path / "cred.db"
    sync_engine = create_engine(f"sqlite:///{db.as_posix()}")
    NikiCredential.__table__.create(sync_engine, checkfirst=True)
    sync_engine.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    monkeypatch.setattr(
        base_models,
        "async_maker",
        async_sessionmaker(engine, expire_on_commit=False),
    )


class TestCredentialPersistence:
    def test_save_real_insert(self, cred_db):
        """保存凭证必须能真实 INSERT(cookie NOT NULL 曾炸掉落库)。"""
        row = asyncio.run(
            NikiCredential.save_credential(
                user_id="u1",
                bot_id="onebot",
                account="user@example.com",
                password="p@ss",
            )
        )
        assert row.id is not None
        assert row.cookie == ""  # 基类 NOT NULL 列已显式补空串

        latest = asyncio.run(
            NikiCredential.get_latest_credential(
                user_id="u1",
                bot_id="onebot",
            )
        )
        assert latest is not None
        assert latest.reveal() == ("user@example.com", "p@ss")

    def test_upsert_same_account(self, cred_db):
        """同账号再次保存应 upsert 而非新增行。"""
        for pwd in ("first", "second"):
            asyncio.run(
                NikiCredential.save_credential(
                    user_id="u1",
                    bot_id="onebot",
                    account="user@example.com",
                    password=pwd,
                )
            )
        rows = asyncio.run(
            NikiCredential.list_credentials(
                user_id="u1",
                bot_id="onebot",
            )
        )
        assert len(rows) == 1
        assert rows[0].reveal()[1] == "second"

    def test_cap_five_credentials(self, cred_db):
        """单用户最多保留 5 组凭证。"""
        for i in range(7):
            asyncio.run(
                NikiCredential.save_credential(
                    user_id="u2",
                    bot_id="onebot",
                    account=f"acc{i}",
                    password="x",
                )
            )
        rows = asyncio.run(
            NikiCredential.list_credentials(
                user_id="u2",
                bot_id="onebot",
            )
        )
        assert len(rows) == 5
        assert all("acc0" not in r.account_mask for r in rows)
        assert all("acc1" not in r.account_mask for r in rows)

    def test_delete_credentials(self, cred_db):
        asyncio.run(
            NikiCredential.save_credential(
                user_id="u3",
                bot_id="onebot",
                account="a",
                password="b",
            )
        )
        n = asyncio.run(
            NikiCredential.delete_credentials(
                user_id="u3",
                bot_id="onebot",
            )
        )
        assert n == 1
        assert (
            asyncio.run(
                NikiCredential.get_latest_credential(
                    user_id="u3",
                    bot_id="onebot",
                )
            )
            is None
        )


class TestStatusCounts:
    """「core 状态」指标(niki_status)用的只读计数: 走真实 sqlite, 口径与登录/自动登录一致。"""

    @pytest.fixture()
    def niki_db(self, tmp_path: Path, monkeypatch) -> None:
        db = tmp_path / "status.db"
        sync_engine = create_engine(f"sqlite:///{db.as_posix()}")
        NikiUser.__table__.create(sync_engine, checkfirst=True)
        NikiCredential.__table__.create(sync_engine, checkfirst=True)
        sync_engine.dispose()

        engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
        monkeypatch.setattr(
            base_models,
            "async_maker",
            async_sessionmaker(engine, expire_on_commit=False),
        )

    def test_counts_follow_real_rows(self, niki_db):
        from gsuid_core.plugins.NIKIUID.NIKIUID import niki_status

        assert asyncio.run(niki_status.get_bound_accounts()) == 0
        assert asyncio.run(niki_status.get_saved_credentials()) == 0

        asyncio.run(NikiUser.save_token(user_id="u1", bot_id="onebot", openid="o1", token="tok", uid="100"))
        asyncio.run(
            NikiCredential.save_credential(user_id="u1", bot_id="onebot", account="a@b.c", password="p")
        )
        assert asyncio.run(niki_status.get_bound_accounts()) == 1
        assert asyncio.run(niki_status.get_saved_credentials()) == 1

    def test_status_registered_with_local_only_metrics(self):
        from gsuid_core.status.plugin_status import plugins_status
        from gsuid_core.plugins.NIKIUID.NIKIUID import niki_status

        status = plugins_status["NIKIUID"]
        assert niki_status.ICON.is_file()  # 图标路径独立于 niki_help 推导, 不依赖模块导入顺序
        assert set(status["status"]) == {"绑定账号", "保存凭证", "登录中"}
        for func in status["status"].values():
            assert asyncio.iscoroutinefunction(func)

    def test_pending_logins_counts_only_unfinished_sessions(self):
        from gsuid_core.plugins.NIKIUID.NIKIUID import niki_status
        from gsuid_core.plugins.NIKIUID.NIKIUID.niki_login.login_service import LOGIN_CACHE, LoginState

        assert asyncio.run(niki_status.get_pending_logins()) == 0
        LOGIN_CACHE.set("p1", LoginState(user_id="u1", bot_id="b", group_id=None))
        refreshing = LoginState(user_id="u2", bot_id="b", group_id=None)
        refreshing.status = "refreshing"
        LOGIN_CACHE.set("p2", refreshing)
        done = LoginState(user_id="u3", bot_id="b", group_id=None)
        done.status = "success"
        done.ok = True
        LOGIN_CACHE.set("p3", done)
        assert asyncio.run(niki_status.get_pending_logins()) == 2
