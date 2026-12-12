"""SQLite 数据库连接与启动初始化管理。"""

import sqlite3
import time
from pathlib import Path

from .migrations import run_migrations


def connect(db_path: Path):
    """建立配置好 WAL 与外键约束的 SQLite 连接。"""
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    return db


def _heal_startup_state(db: sqlite3.Connection) -> None:
    """执行幂等启动自愈：恢复崩溃遗留投递任务并修补 PVE/Watchtower 监控边界状态。"""
    db.execute(
        "UPDATE deliveries SET status='retry', next_attempt_at=? WHERE status='processing'",
        (time.time(),),
    )
    db.execute(
        """UPDATE monitors SET status='healthy'
           WHERE provider='pve' AND status='error'
             AND lower(summary) NOT LIKE '%failed%'
             AND lower(summary) NOT LIKE '%failure%'
             AND lower(summary) NOT LIKE '%error%'
             AND lower(summary) NOT LIKE '%aborted%'
             AND lower(summary) NOT LIKE '%timeout%'
             AND (
               lower(summary) LIKE '%successful%'
               OR lower(summary) LIKE '% success%'
               OR lower(summary) LIKE '% ok%'
               OR lower(summary) LIKE '% ok'
               OR lower(summary) LIKE '%：ok'
               OR lower(summary) LIKE '%：ok %'
               OR lower(summary) LIKE '%:ok'
               OR lower(summary) LIKE '%:ok %'
             )"""
    )
    db.execute(
        """UPDATE platform_events SET status='resolved'
           WHERE source='pve' AND status='open' AND entity_key IN
             (SELECT entity_key FROM monitors WHERE provider='pve' AND status='healthy')"""
    )
    db.execute(
        """UPDATE monitors SET name='Watchtower · ' || name,
             summary='Watchtower 已上报容器镜像检查结果'
           WHERE provider='watchtower' AND name NOT LIKE 'Watchtower · %'"""
    )


def prepare_db(db_path: Path):
    """初始化数据库版本化迁移、执行启动自愈状态修补，并收紧文件权限。"""
    db_path = Path(db_path)
    run_migrations(db_path, connect_fn=connect)
    db = connect(db_path)
    try:
        with db:
            _heal_startup_state(db)
    finally:
        db.close()
    db_path.chmod(0o600)
