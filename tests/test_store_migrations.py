"""SQLite 版本化迁移框架、并发锁、在线备份与 `plugins.config` JSON 化测试。"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from notifyhub.store import Store, migrations
from notifyhub.store.db import connect, prepare_db
from notifyhub.store.plugin_repo import PluginRepo


def _create_legacy_v06_db(db_path, plugin_rows=None):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    try:
        db.executescript(
            """
            CREATE TABLE cache (
                id INTEGER PRIMARY KEY,
                namespace VARCHAR(255) NOT NULL,
                "key" VARCHAR(255) NOT NULL UNIQUE,
                value TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            );
            CREATE TABLE plugins (
                id INTEGER PRIMARY KEY,
                plugin_id VARCHAR(255) NOT NULL UNIQUE,
                plugin_name VARCHAR(255) NOT NULL UNIQUE,
                config VARCHAR(255) NOT NULL,
                status INTEGER NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            );
            CREATE TABLE outbox (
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
            CREATE TABLE deliveries (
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
            """
        )
        if plugin_rows:
            db.executemany(
                """INSERT INTO plugins
                   (id, plugin_id, plugin_name, config, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                plugin_rows,
            )
        db.execute(
            """INSERT INTO outbox
               (id, route_id, route_name, title, content, push_img_url, push_link_url, status, created_at, updated_at)
               VALUES ('ob1', 'r1', '默认路由', 't', 'c', NULL, NULL, 'pending', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
        )
        db.commit()
    finally:
        db.close()


def _column_info(db: sqlite3.Connection, table: str) -> dict[str, sqlite3.Row]:
    db.row_factory = sqlite3.Row
    return {row["name"]: row for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


def test_fresh_db_initializes_latest_schema_without_backup(tmp_path):
    store = Store(tmp_path)
    db_path = tmp_path / "db" / "main.db"

    assert list((tmp_path / "db").glob("main.db.backup-v*")) == []
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    lock_path = tmp_path / "db" / ".main.db.migrate.lock"
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        rows = db.execute(
            "SELECT version, name, applied_at, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert [(r["version"], r["name"]) for r in rows] == [
            (1, "baseline_0_6_x"),
            (2, "plugins_config_to_json"),
            (3, "task_runs_started_at_index"),
        ]
        assert all(r["applied_at"] and r["checksum"] for r in rows)
        cols = _column_info(db, "plugins")
        assert cols["config"]["type"].upper() == "TEXT"
        assert cols["config"]["notnull"] == 1


def test_legacy_v06_db_migrates_with_online_backup_and_preserves_ids(tmp_path):
    db_path = tmp_path / "db" / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (10, "demo_repr", "Demo Repr", "{'api_key': 'demo-k', 'enabled': True, 'retries': 3}", 1, "2025-01-01 00:00:00", "2025-02-01 00:00:00"),
            (25, "demo_json", "Demo JSON", '{"route_id": "r1", "label": "中文"}', 0, "2025-03-01 00:00:00", "2025-04-01 00:00:00"),
            (30, "demo_empty", "Demo Empty", "", 1, "2025-05-01 00:00:00", "2025-06-01 00:00:00"),
        ],
    )

    store = Store(tmp_path)

    backups = list((tmp_path / "db").glob("main.db.backup-v1-to-v3-*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600

    # 验证备份本身完整性与保留的旧表结构/旧数据
    with sqlite3.connect(backups[0]) as bdb:
        bdb.row_factory = sqlite3.Row
        assert bdb.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert _column_info(bdb, "plugins")["config"]["type"].upper() == "VARCHAR(255)"
        old_row = bdb.execute("SELECT id, config FROM plugins WHERE plugin_id='demo_repr'").fetchone()
        assert old_row["id"] == 10
        assert old_row["config"] == "{'api_key': 'demo-k', 'enabled': True, 'retries': 3}"

    # 验证迁移后主库结构、主键、时间戳与标准 JSON 数据
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert _column_info(db, "plugins")["config"]["type"].upper() == "TEXT"
        rows = {
            row["plugin_id"]: dict(row)
            for row in db.execute("SELECT * FROM plugins ORDER BY id").fetchall()
        }

    assert rows["demo_repr"]["id"] == 10
    assert rows["demo_repr"]["created_at"] == "2025-01-01 00:00:00"
    assert rows["demo_repr"]["updated_at"] == "2025-02-01 00:00:00"
    assert json.loads(rows["demo_repr"]["config"]) == {"api_key": "demo-k", "enabled": True, "retries": 3}

    assert rows["demo_json"]["id"] == 25
    assert rows["demo_json"]["status"] == 0
    assert "中文" in rows["demo_json"]["config"]
    assert json.loads(rows["demo_json"]["config"]) == {"route_id": "r1", "label": "中文"}

    assert rows["demo_empty"]["id"] == 30
    assert rows["demo_empty"]["config"] == "{}"
    assert store.get_plugin_config("demo_repr") == {"api_key": "demo-k", "enabled": True, "retries": 3}


def test_dirty_plugin_config_wraps_legacy_raw_with_warning(tmp_path, caplog):
    db_path = tmp_path / "db" / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (1, "bad_syntax", "Bad Syntax", "corrupted{{", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
            (2, "non_dict_list", "List Value", "[1, 2]", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
            (3, "non_dict_scalar", "Scalar Value", "12345", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
        ],
    )

    with caplog.at_level(logging.WARNING, logger="notifyhub.store.migrations"):
        store = Store(tmp_path)

    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warning_messages) == 3
    assert any("bad_syntax" in msg for msg in warning_messages)
    assert any("non_dict_list" in msg for msg in warning_messages)
    assert any("non_dict_scalar" in msg for msg in warning_messages)

    with store.connect() as db:
        raw_map = {
            row["plugin_id"]: row["config"]
            for row in db.execute("SELECT plugin_id, config FROM plugins").fetchall()
        }
    assert json.loads(raw_map["bad_syntax"]) == {"_legacy_raw": "corrupted{{"}
    assert json.loads(raw_map["non_dict_list"]) == {"_legacy_raw": "[1, 2]"}
    assert json.loads(raw_map["non_dict_scalar"]) == {"_legacy_raw": "12345"}
    assert store.get_plugin_config("bad_syntax") == {"_legacy_raw": "corrupted{{"}


def test_failed_migration_rolls_back_and_restores_backup(tmp_path, monkeypatch):
    db_path = tmp_path / "db" / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (1, "p1", "Plugin 1", "{'k': 'v1'}", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
            (2, "p2", "Plugin 2", "{'k': 'v2'}", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
        ],
    )

    original_normalize = migrations._normalize_plugin_config_to_json
    calls = {"count": 0}

    def flaky_normalize(plugin_id, raw):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("injected migration failure")
        return original_normalize(plugin_id, raw)

    monkeypatch.setattr(migrations, "_normalize_plugin_config_to_json", flaky_normalize)

    with pytest.raises(RuntimeError, match="injected migration failure"):
        prepare_db(db_path)

    backups = list((tmp_path / "db").glob("main.db.backup-v1-to-v3-*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600

    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert _column_info(db, "plugins")["config"]["type"].upper() == "VARCHAR(255)"
        rows = {row["plugin_id"]: row["config"] for row in db.execute("SELECT plugin_id, config FROM plugins")}
        assert rows == {"p1": "{'k': 'v1'}", "p2": "{'k': 'v2'}"}
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1

    # 移除故障注入后再次启动，应从 v1 自动完成 v2、v3 迁移
    monkeypatch.undo()
    store = Store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert _column_info(db, "plugins")["config"]["type"].upper() == "TEXT"
    assert store.get_plugin_config("p1") == {"k": "v1"}
    assert store.get_plugin_config("p2") == {"k": "v2"}


def test_failed_migration_restores_disk_from_backup_even_after_partial_commit(tmp_path, monkeypatch):
    db_path = tmp_path / "db" / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (1, "p1", "Plugin 1", "{'k': 'v1'}", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
        ],
    )

    def corrupt_then_fail(db: sqlite3.Connection) -> None:
        db.execute("DROP TABLE plugins")
        db.execute("COMMIT")
        raise RuntimeError("post-commit crash")

    patched = tuple(
        migrations.Migration(
            version=m.version,
            name=m.name,
            checksum=m.checksum,
            apply=corrupt_then_fail if m.version == 2 else m.apply,
        )
        for m in migrations.MIGRATIONS
    )
    monkeypatch.setattr(migrations, "MIGRATIONS", patched)

    with pytest.raises(RuntimeError, match="post-commit crash"):
        prepare_db(db_path)

    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert _column_info(db, "plugins")["config"]["type"].upper() == "VARCHAR(255)"
        row = db.execute("SELECT config FROM plugins WHERE plugin_id='p1'").fetchone()
        assert row["config"] == "{'k': 'v1'}"


def test_migration_is_idempotent_across_repeated_startups(tmp_path):
    db_path = tmp_path / "db" / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (1, "p1", "Plugin 1", "{'k': 'v1'}", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
        ],
    )

    for _ in range(4):
        store = Store(tmp_path)
        assert store.get_plugin_config("p1") == {"k": "v1"}
        with store.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 3
            assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 3
            assert db.execute("SELECT COUNT(*) FROM plugins").fetchone()[0] == 1

    backups = list((tmp_path / "db").glob("main.db.backup-v*"))
    assert len(backups) == 1


def test_migration_backup_rotation_keeps_latest_five(tmp_path):
    db_dir = tmp_path / "db"
    db_path = db_dir / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (1, "p1", "Plugin 1", "{'k': 'v1'}", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
        ],
    )

    old_names = []
    for idx in range(7):
        bpath = db_dir / f"main.db.backup-v1-to-v2-2026010100000{idx}"
        bpath.write_bytes(f"dummy-{idx}".encode("utf-8"))
        os.utime(bpath, (1700000000 + idx, 1700000000 + idx))
        old_names.append(bpath.name)

    prepare_db(db_path)

    remaining = sorted(p.name for p in db_dir.glob("main.db.backup-v*"))
    assert len(remaining) == 5
    for stale in old_names[:3]:
        assert stale not in remaining
    for kept in old_names[3:]:
        assert kept in remaining


def test_plugin_repo_writes_standard_json_and_keeps_literal_read_fallback(tmp_path):
    db_path = tmp_path / "db" / "main.db"
    prepare_db(db_path)
    repo = PluginRepo(lambda: connect(db_path))

    repo.save_plugin_config("p_one", "Plugin One", {"token": "abc", "标签": "中文", "enabled": True})
    repo.save_plugin_configs(
        [
            {
                "plugin_id": "p_two",
                "plugin_name": "Plugin Two",
                "config": {"items": [1, 2], "nested": {"ok": False}},
                "status": 0,
            }
        ]
    )

    with connect(db_path) as db:
        raw_one = db.execute("SELECT config FROM plugins WHERE plugin_id='p_one'").fetchone()[0]
        raw_two = db.execute("SELECT config FROM plugins WHERE plugin_id='p_two'").fetchone()[0]
        db.execute(
            """INSERT INTO plugins
               (plugin_id, plugin_name, config, status, created_at, updated_at)
               VALUES ('p_lit', 'Plugin Lit', "{'legacy': True, 'count': 2}", 1, '2026-01-01', '2026-01-01')"""
        )

    assert '"标签": "中文"' in raw_one
    assert json.loads(raw_one) == {"token": "abc", "标签": "中文", "enabled": True}
    assert json.loads(raw_two) == {"items": [1, 2], "nested": {"ok": False}}
    assert repo.get_plugin_config("p_lit") == {"legacy": True, "count": 2}


def test_concurrent_prepare_db_is_serialized_by_flock(tmp_path):
    db_path = tmp_path / "db" / "main.db"
    _create_legacy_v06_db(
        db_path,
        plugin_rows=[
            (1, "p1", "Plugin 1", "{'k': 'v1'}", 1, "2025-01-01 00:00:00", "2025-01-01 00:00:00"),
        ],
    )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(prepare_db, db_path) for _ in range(4)]
        for fut in futures:
            fut.result()

    backups = list((tmp_path / "db").glob("main.db.backup-v1-to-v3-*"))
    assert len(backups) == 1
    with connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert json.loads(db.execute("SELECT config FROM plugins WHERE plugin_id='p1'").fetchone()[0]) == {"k": "v1"}
