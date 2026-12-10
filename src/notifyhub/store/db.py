"""SQLite 数据库连接与启动初始化管理。"""

import sqlite3
import time
from pathlib import Path


def connect(db_path: Path):
    """建立配置好 WAL 与外键约束的 SQLite 连接。"""
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    return db


def prepare_db(db_path: Path):
    """初始化数据库表结构、索引与启动自愈状态修补，并收紧文件权限。"""
    with connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS cache (
                id INTEGER PRIMARY KEY,
                namespace VARCHAR(255) NOT NULL,
                "key" VARCHAR(255) NOT NULL UNIQUE,
                value TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            );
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
            );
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
            );
            CREATE TABLE IF NOT EXISTS plugins (
                id INTEGER PRIMARY KEY,
                plugin_id VARCHAR(255) NOT NULL UNIQUE,
                plugin_name VARCHAR(255) NOT NULL UNIQUE,
                config VARCHAR(255) NOT NULL,
                status INTEGER NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            );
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
            );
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
            );
            CREATE INDEX IF NOT EXISTS idx_deliveries_ready
                ON deliveries(status, next_attempt_at, id);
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
            );
            CREATE INDEX IF NOT EXISTS idx_platform_events_domain_created
                ON platform_events(domain, id DESC);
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
            );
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
            );
            CREATE TABLE IF NOT EXISTS task_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_ms INTEGER,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_task_runs_task_id ON task_runs(task_id, id DESC);
            """
        )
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
    Path(db_path).chmod(0o600)
