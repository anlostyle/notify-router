"""SQLite 版本化迁移框架：支持跨进程排他锁、在线一致性备份与失败自动回滚。"""

from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .common import localnow

logger = logging.getLogger(__name__)

MAX_MIGRATION_BACKUPS = 5

SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    checksum TEXT NOT NULL
)
""".strip()

_KNOWN_BUSINESS_TABLES = frozenset(
    {
        "cache",
        "notify_daily_summary",
        "notify_records",
        "plugins",
        "outbox",
        "deliveries",
        "platform_events",
        "monitors",
        "platform_tasks",
        "task_runs",
    }
)


def _schema_statements(plugins_config_type: str) -> list[str]:
    """生成全量建表与索引语句（`plugins.config` 列类型按版本参数化）。"""
    return [
        """
        CREATE TABLE IF NOT EXISTS cache (
            id INTEGER PRIMARY KEY,
            namespace VARCHAR(255) NOT NULL,
            "key" VARCHAR(255) NOT NULL UNIQUE,
            value TEXT NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
        """.strip(),
        """
        CREATE TABLE IF NOT EXISTS notify_daily_summary (
            id INTEGER PRIMARY KEY,
            date VARCHAR(10) NOT NULL,
            route_id VARCHAR(255) NOT NULL,
            route_name VARCHAR(255) NOT NULL,
            channel_name VARCHAR(255) NOT NULL,
            success_count INTEGER NOT NULL,
            fail_count INTEGER NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            CONSTRAINT uq_summary_date_route_channel UNIQUE (date, route_id, channel_name)
        )
        """.strip(),
        """
        CREATE TABLE IF NOT EXISTS notify_records (
            id INTEGER PRIMARY KEY,
            route_id VARCHAR(255) NOT NULL,
            route_name VARCHAR(255) NOT NULL,
            channel_name VARCHAR(255) NOT NULL,
            msg_title VARCHAR(255) NOT NULL,
            msg_content TEXT NOT NULL,
            push_time DATETIME NOT NULL,
            status INTEGER NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
        """.strip(),
        f"""
        CREATE TABLE IF NOT EXISTS plugins (
            id INTEGER PRIMARY KEY,
            plugin_id VARCHAR(255) NOT NULL UNIQUE,
            plugin_name VARCHAR(255) NOT NULL UNIQUE,
            config {plugins_config_type} NOT NULL,
            status INTEGER NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
        """.strip(),
        """
        CREATE TABLE IF NOT EXISTS outbox (
            id TEXT PRIMARY KEY,
            route_id TEXT NOT NULL,
            route_name TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            push_img_url TEXT,
            push_link_url TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """.strip(),
        """
        CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            outbox_id TEXT NOT NULL REFERENCES outbox(id) ON DELETE CASCADE,
            channel_name TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL NOT NULL,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(outbox_id, channel_name)
        )
        """.strip(),
        "CREATE INDEX IF NOT EXISTS idx_deliveries_ready ON deliveries(status, next_attempt_at, id)",
        """
        CREATE TABLE IF NOT EXISTS platform_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT NOT NULL,
            source TEXT NOT NULL,
            event_type TEXT NOT NULL,
            entity_key TEXT NOT NULL,
            severity TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """.strip(),
        "CREATE INDEX IF NOT EXISTS idx_platform_events_domain_created ON platform_events(domain, id DESC)",
        """
        CREATE TABLE IF NOT EXISTS monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            entity_key TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}',
            last_checked_at TEXT NOT NULL,
            last_changed_at TEXT NOT NULL
        )
        """.strip(),
        """
        CREATE TABLE IF NOT EXISTS platform_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL UNIQUE,
            plugin_id TEXT NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            schedule TEXT NOT NULL,
            enabled INTEGER NOT NULL,
            last_status TEXT NOT NULL DEFAULT 'never',
            last_started_at TEXT,
            last_finished_at TEXT,
            updated_at TEXT NOT NULL
        )
        """.strip(),
        """
        CREATE TABLE IF NOT EXISTS task_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            duration_ms INTEGER,
            error TEXT NOT NULL DEFAULT ''
        )
        """.strip(),
        "CREATE INDEX IF NOT EXISTS idx_task_runs_task_id ON task_runs(task_id, id DESC)",
    ]


# v3 起新增的索引语句（不并入 v1 基线语句，保持各版本迁移语义清晰）。
_V3_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_task_runs_started_at ON task_runs(started_at)",
)


def _latest_schema_statements() -> list[str]:
    """生成最新版本全量建表与索引语句（新库初始化与存量库补表共用）。"""
    return [*_schema_statements("TEXT"), *_V3_INDEX_STATEMENTS]


def _checksum(version: int, name: str, spec: str) -> str:
    payload = f"{version}:{name}:{spec}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _normalize_plugin_config_to_json(plugin_id: str, raw: object) -> str:
    """将历史插件配置安全转换为标准 JSON 对象字符串；异常脏数据按 `_legacy_raw` 包装保留。"""
    if raw is None:
        return "{}"
    if isinstance(raw, dict):
        try:
            return json.dumps(raw, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            logger.warning("插件 %s 配置对象无法序列化为标准 JSON，已按 _legacy_raw 包装保留", plugin_id)
            return json.dumps({"_legacy_raw": str(raw)}, ensure_ascii=False)

    raw_str = str(raw)
    if raw_str.strip() == "":
        return "{}"

    try:
        parsed = json.loads(raw_str)
    except (json.JSONDecodeError, TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        try:
            return json.dumps(parsed, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            pass

    try:
        literal_parsed = ast.literal_eval(raw_str)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        literal_parsed = None
    if isinstance(literal_parsed, dict):
        try:
            return json.dumps(literal_parsed, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            pass

    logger.warning("插件 %s 历史配置非合法 JSON 或字典字面量，已按 _legacy_raw 无损包装保留", plugin_id)
    return json.dumps({"_legacy_raw": raw_str}, ensure_ascii=False)


def _migrate_v1_baseline(db: sqlite3.Connection) -> None:
    """确保 0.6.x 基线表结构完整（幂等补充缺失基线表，不改动既有 `plugins` 表定义）。"""
    for stmt in _schema_statements("VARCHAR(255)"):
        db.execute(stmt)


def _migrate_v2_plugins_config_to_json(db: sqlite3.Connection) -> None:
    """重建 `plugins` 表将 `config` 升级为 `TEXT NOT NULL` 并全量转为标准 JSON。"""
    has_plugins = (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plugins'").fetchone()
        is not None
    )
    if not has_plugins:
        for stmt in _schema_statements("TEXT"):
            if "CREATE TABLE IF NOT EXISTS plugins" in stmt:
                db.execute(stmt)
                return

    db.execute("DROP TABLE IF EXISTS plugins_new")
    db.execute(
        """
        CREATE TABLE plugins_new (
            id INTEGER PRIMARY KEY,
            plugin_id VARCHAR(255) NOT NULL UNIQUE,
            plugin_name VARCHAR(255) NOT NULL UNIQUE,
            config TEXT NOT NULL,
            status INTEGER NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
        """
    )
    rows = db.execute(
        "SELECT id, plugin_id, plugin_name, config, status, created_at, updated_at FROM plugins ORDER BY id ASC"
    ).fetchall()
    converted = [
        (
            row["id"],
            row["plugin_id"],
            row["plugin_name"],
            _normalize_plugin_config_to_json(row["plugin_id"], row["config"]),
            row["status"],
            row["created_at"],
            row["updated_at"],
        )
        for row in rows
    ]
    if converted:
        db.executemany(
            """
            INSERT INTO plugins_new
                (id, plugin_id, plugin_name, config, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            converted,
        )
    db.execute("DROP TABLE plugins")
    db.execute("ALTER TABLE plugins_new RENAME TO plugins")


def _migrate_v3_task_runs_started_at_index(db: sqlite3.Connection) -> None:
    """为 `task_runs(started_at)` 建立索引，支撑按保留期分批清理任务执行记录（幂等）。"""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS task_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            duration_ms INTEGER,
            error TEXT NOT NULL DEFAULT ''
        )
        """
    )
    for stmt in _V3_INDEX_STATEMENTS:
        db.execute(stmt)


@dataclass(frozen=True)
class Migration:
    """单个数据库结构版本迁移定义。"""

    version: int
    name: str
    checksum: str
    apply: Callable[[sqlite3.Connection], None]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="baseline_0_6_x",
        checksum=_checksum(1, "baseline_0_6_x", "plugins.config=VARCHAR(255)"),
        apply=_migrate_v1_baseline,
    ),
    Migration(
        version=2,
        name="plugins_config_to_json",
        checksum=_checksum(2, "plugins_config_to_json", "plugins.config=TEXT NOT NULL;json"),
        apply=_migrate_v2_plugins_config_to_json,
    ),
    Migration(
        version=3,
        name="task_runs_started_at_index",
        checksum=_checksum(3, "task_runs_started_at_index", "index idx_task_runs_started_at ON task_runs(started_at)"),
        apply=_migrate_v3_task_runs_started_at_index,
    ),
)

LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version


@contextmanager
def _migration_lock(db_path: Path):
    """获取跨进程 `flock` 排他迁移锁，防止多进程并发迁移竞态。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = db_path.parent / f".{db_path.name}.migrate.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _next_backup_path(db_path: Path, from_version: int, to_version: int) -> Path:
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d%H%M%S-%f")
    prefix = f"{db_path.name}.backup-v{from_version}-to-v{to_version}-{stamp}"
    candidate = db_path.parent / prefix
    seq = 1
    while candidate.exists() or (db_path.parent / f".{candidate.name}.tmp").exists():
        candidate = db_path.parent / f"{prefix}-{seq:02d}"
        seq += 1
    return candidate


def _prune_migration_backups(db_path: Path, keep: int = MAX_MIGRATION_BACKUPS) -> None:
    """仅保留最近 `keep` 份在线迁移备份文件。"""
    backups = [
        path
        for path in db_path.parent.glob(f"{db_path.name}.backup-v*")
        if path.is_file() and not path.name.endswith(".tmp")
    ]
    backups.sort(key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    for stale in backups[keep:]:
        stale.unlink(missing_ok=True)


def _create_online_backup(
    db_path: Path,
    from_version: int,
    to_version: int,
    connect_fn: Callable[[Path], sqlite3.Connection],
) -> Path:
    """使用 `sqlite3.Connection.backup()` 生成 0o600 在线一致性迁移快照。"""
    backup_path = _next_backup_path(db_path, from_version, to_version)
    tmp_path = db_path.parent / f".{backup_path.name}.tmp"
    tmp_path.unlink(missing_ok=True)
    source = connect_fn(db_path)
    destination = sqlite3.connect(tmp_path)
    try:
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        tmp_path.chmod(0o600)
        os.replace(tmp_path, backup_path)
        backup_path.chmod(0o600)
    finally:
        tmp_path.unlink(missing_ok=True)
    _prune_migration_backups(db_path)
    return backup_path


def _unlink_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _restore_from_backup(db_path: Path, backup_path: Path) -> None:
    """迁移失败时从一致性快照原子还原主库并清理残留 WAL/SHM 边车文件。"""
    restore_tmp = db_path.parent / f".{db_path.name}.restore.tmp"
    restore_tmp.unlink(missing_ok=True)
    try:
        shutil.copyfile(backup_path, restore_tmp)
        restore_tmp.chmod(0o600)
        _unlink_wal_sidecars(db_path)
        os.replace(restore_tmp, db_path)
        db_path.chmod(0o600)
        _unlink_wal_sidecars(db_path)
    finally:
        restore_tmp.unlink(missing_ok=True)


def _open_migration_db(
    db_path: Path, connect_fn: Callable[[Path], sqlite3.Connection]
) -> sqlite3.Connection:
    db = connect_fn(db_path)
    db.isolation_level = None
    return db


def _inspect_schema(db: sqlite3.Connection) -> tuple[set[str], int, dict[int, str]]:
    existing_tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    user_version = int(db.execute("PRAGMA user_version").fetchone()[0])
    applied: dict[int, str] = {}
    if "schema_migrations" in existing_tables:
        for row in db.execute("SELECT version, name FROM schema_migrations ORDER BY version ASC"):
            applied[int(row["version"])] = str(row["name"])
    return existing_tables, user_version, applied


def _record_migration(db: sqlite3.Connection, migration: Migration) -> None:
    db.execute(
        """
        INSERT OR REPLACE INTO schema_migrations (version, name, applied_at, checksum)
        VALUES (?, ?, ?, ?)
        """,
        (migration.version, migration.name, localnow(), migration.checksum),
    )


def _initialize_fresh_db(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(SCHEMA_MIGRATIONS_DDL)
        for stmt in _latest_schema_statements():
            db.execute(stmt)
        for migration in MIGRATIONS:
            _record_migration(db, migration)
        db.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION}")
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _recognize_legacy_baseline(db: sqlite3.Connection) -> int:
    """将无版本元信息的 0.6.x 存量库识别为基线 v1 并写入版本元数据。"""
    baseline = MIGRATIONS[0]
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(SCHEMA_MIGRATIONS_DDL)
        baseline.apply(db)
        _record_migration(db, baseline)
        db.execute("PRAGMA user_version = 1")
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return 1


def _ensure_latest_tables_exist(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(SCHEMA_MIGRATIONS_DDL)
        for stmt in _latest_schema_statements():
            db.execute(stmt)
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def run_migrations(db_path: Path, connect_fn: Callable[[Path], sqlite3.Connection]) -> None:
    """在跨进程排他锁保护下完成 SQLite 建表、基线识别与增量版本迁移。"""
    db_path = Path(db_path)
    with _migration_lock(db_path):
        db = _open_migration_db(db_path, connect_fn)
        try:
            existing_tables, user_version, applied = _inspect_schema(db)
            max_applied = max(applied.keys(), default=0)
            if max_applied > LATEST_SCHEMA_VERSION or user_version > LATEST_SCHEMA_VERSION:
                raise RuntimeError(
                    f"数据库结构版本 ({max(max_applied, user_version)}) 高于当前支持版本 ({LATEST_SCHEMA_VERSION})"
                )

            has_business_tables = bool(existing_tables & _KNOWN_BUSINESS_TABLES)
            if not has_business_tables and not applied and user_version == 0:
                _initialize_fresh_db(db)
                db_path.chmod(0o600)
                return

            if not applied and user_version == 0:
                current_version = _recognize_legacy_baseline(db)
            else:
                current_version = max(max_applied, user_version)
                if not applied and user_version > 0:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        db.execute(SCHEMA_MIGRATIONS_DDL)
                        for migration in MIGRATIONS:
                            if migration.version <= current_version:
                                _record_migration(db, migration)
                        db.execute("COMMIT")
                    except Exception:
                        if db.in_transaction:
                            db.execute("ROLLBACK")
                        raise
                elif user_version != current_version:
                    db.execute(f"PRAGMA user_version = {current_version}")

            pending = [migration for migration in MIGRATIONS if migration.version > current_version]
            if not pending:
                _ensure_latest_tables_exist(db)
                db_path.chmod(0o600)
                return
        finally:
            db.close()

        target_version = pending[-1].version
        backup_path = _create_online_backup(db_path, current_version, target_version, connect_fn)
        db = _open_migration_db(db_path, connect_fn)
        try:
            for migration in pending:
                db.execute("BEGIN IMMEDIATE")
                migration.apply(db)
                _record_migration(db, migration)
                db.execute(f"PRAGMA user_version = {migration.version}")
                db.execute("COMMIT")
        except Exception:
            try:
                if db.in_transaction:
                    db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            db.close()
            _restore_from_backup(db_path, backup_path)
            logger.exception("SQLite 迁移 v%s -> v%s 失败，已从备份 %s 原子还原", current_version, target_version, backup_path.name)
            raise
        finally:
            try:
                db.close()
            except sqlite3.Error:
                pass
        db_path.chmod(0o600)
