import asyncio

from gsuid_core.sv import Plugins
from gsuid_core.gss import gss
from gsuid_core.logger import logger
from gsuid_core.server import on_core_shutdown

Plugins(
    name="NIKIUID",
    force_prefix=["niki", "nk"],
    allow_empty_prefix=False,
)


def _check_dependencies() -> None:
    """导入期自检: 缺运行时依赖时在启动日志里直接喊出来。

    python-snappy 不随 gsuid_core 安装, 缺了它 note/book/info 解不开 —— 共鸣抽数、
    已共鸣套装、实时体力全部拿不到, 而这些失败以前只会在用户刷新时静默落进日志。
    """
    try:
        import snappy  # noqa: F401
    except ImportError:
        logger.warning(
            "[NIKIUID] 缺少依赖 python-snappy: 共鸣抽数 / 已共鸣套装 / 实时体力都将不可用。"
            "请执行 pip install python-snappy 后重启 core"
        )


_check_dependencies()


@gss.on_bot_connect
async def niki_migrate_on_startup():
    """bot 启动时自动迁移旧的文件缓存到 DB。

    幂等:已迁移的文件会跳过,DB 里已有 openid 的也会跳过。
    失败的文件保留原样,下次启动再试。
    """
    await asyncio.sleep(3)  # 等 DB 引擎初始化完成
    try:
        # schema 迁移先行(核心 trans_adapter 在插件加载前 drain exec_list,
        # 插件迁移语句赶不上,必须在这里重放;详见 utils.database.migrate_schema)
        from .utils.database import migrate_schema

        await migrate_schema()
    except Exception as e:
        logger.warning(f"[NIKIUID] schema 迁移失败: {e}")
    try:
        from .utils.migrate import migrate_file_cache_to_db

        count = await migrate_file_cache_to_db()
        if count > 0:
            logger.success(f"[NIKIUID] 自动迁移完成: {count} 条文件缓存已导入 DB")
    except Exception as e:
        logger.warning(f"[NIKIUID] 自动迁移失败: {e}")


@on_core_shutdown
async def niki_close_http_clients():
    """停机时关掉按事件循环缓存的共享 HTTP 会话(aiohttp + httpx)。"""
    from .utils.utils import close_shared_clients

    await close_shared_clients()
