"""依赖注入：请求级数据库连接 + Repository。

Schema 初始化在每个进程中首次访问数据库时执行一次；文件数据库的连接则按请求创建和
关闭，避免并发 API 请求共享一个 SQLite Connection。内存数据库保留单连接，以支持测试。
"""
from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path

from fastapi import Depends

from modules.player.repository import PlayerRepository
from shared.db.connection import Database

__all__ = ["get_db", "get_repo"]

# 仅在 :memory: 模式下保留进程级连接；生产文件库使用请求级连接。
_db: Database | None = None
_initialized_paths: set[str] = set()
_schema_initialization_lock = threading.Lock()


def _get_db_path() -> str:
    """从 config 读取 db_path，相对路径转为基于项目根目录的绝对路径。"""
    from config import DB_PATH

    if os.path.isabs(DB_PATH):
        return DB_PATH
    # 项目根目录 = config/ 的父目录
    root = Path(__file__).parent.parent
    return str(root / DB_PATH)


def _ensure_schema_initialized(db_path: str) -> None:
    """确保当前进程对一个文件库只执行一次 schema bootstrap。"""
    resolved_path = os.path.realpath(os.path.abspath(db_path))
    if resolved_path in _initialized_paths:
        return

    with _schema_initialization_lock:
        if resolved_path in _initialized_paths:
            return
        candidate = Database(db_path)
        try:
            candidate.init_schema()
        except Exception:
            # A transient SQLite lock during concurrent service startup must
            # not leave this worker caching a partially initialized schema state.
            candidate.close()
            raise
        candidate.close()
        _initialized_paths.add(resolved_path)


def get_db() -> Iterator[Database]:
    """提供一个请求级连接；内存数据库使用单例以保持数据共享。"""
    global _db
    db_path = _get_db_path()

    if db_path == ":memory:":
        if _db is None:
            candidate = Database(db_path)
            try:
                candidate.init_schema()
            except Exception:
                candidate.close()
                raise
            _db = candidate
        yield _db
        return

    _ensure_schema_initialized(db_path)
    request_db = Database(db_path)
    try:
        yield request_db
    finally:
        request_db.close()


def get_repo(db: Database = Depends(get_db)) -> PlayerRepository:
    """创建绑定到同一请求数据库连接的 PlayerRepository。"""
    return PlayerRepository(db.conn)
