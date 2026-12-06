"""数据库入口，供互刷系统手动维护命令共用。"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from shared.db.connection import Database
from shared.db.core import CoreDatabase, resolve_database_url


def _default_db_path() -> Path:
    from config import DB_PATH

    root = Path(__file__).resolve().parents[1]
    path = Path(DB_PATH)
    return path if path.is_absolute() else root / path


@contextmanager
def opened_farm_database(db_path: str | Path | None = None):
    """打开互刷账号运维库。

    未设置 ``DATABASE_URL`` 时保留旧 SQLite 入口和仅创建互刷系统表的行为；显式
    URL 使用 Core 会话。显式 SQLite URL 仍做互刷表 bootstrap，PostgreSQL 则要求
    部署前先运行 Alembic。自定义 ``--db-path`` 与环境 URL 同时出现时拒绝猜测目标。
    """
    raw_url = os.environ.get("DATABASE_URL")
    if raw_url:
        if db_path is not None:
            raise ValueError("指定 DATABASE_URL 时不能同时使用 --db-path")
        url = resolve_database_url(raw_url)
        if url.get_backend_name() == "sqlite":
            path = url.database
            if path in {None, "", ":memory:"}:
                raise ValueError("互刷账号运维不支持独立 SQLite 内存 URL")
            from scripts.prepare_farm_system import ensure_farm_system_schema

            ensure_farm_system_schema(Path(path))

        database = CoreDatabase(url)
        try:
            with database.session() as session:
                yield session
        finally:
            database.dispose()
        return

    path = Path(db_path) if db_path is not None else _default_db_path()
    from scripts.prepare_farm_system import ensure_farm_system_schema

    ensure_farm_system_schema(path)
    database = Database(str(path))
    try:
        yield database
    finally:
        database.close()
