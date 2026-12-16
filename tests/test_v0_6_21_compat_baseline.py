"""0.6.21 旧版完整数据卷夹具兼容性与零丢数回归守门测试。"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import stat
from pathlib import Path

from fastapi.testclient import TestClient

from notifyhub import worker as worker_module
from notifyhub.app_factory import create_app
from notifyhub.store import Store
from notifyhub.worker import DeliveryWorker
from tests.fixtures.v0_6_21 import build_v0_6_21_data_dir

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(name: str, relative_path: str):
    path = _REPO_ROOT / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _status_counts(store: Store) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in store.delivery_status(limit=500):
        status = item["status"]
        counts[status] = counts.get(status, 0) + 1
    return counts


def _table_counts(store: Store) -> dict[str, int]:
    tables = (
        "cache",
        "notify_daily_summary",
        "notify_records",
        "plugins",
        "outbox",
        "deliveries",
        "monitors",
        "platform_events",
        "platform_tasks",
        "task_runs",
    )
    with store.connect() as db:
        return {table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in tables}


def test_v0_6_21_store_loads_all_domains_without_data_loss(tmp_path):
    """验证 0.6.21 全域数据加载零丢失，且 PVE/Watchtower 自愈正反边界均准确。"""
    meta = build_v0_6_21_data_dir(tmp_path)
    store = Store(tmp_path)

    # 1. 主配置与标量字段规范化
    config = store.config
    assert config["app"]["app_name"] == "NotifyHub 0.6.21"
    assert config["app"]["plugin_sources"] == ["https://example.invalid/plugin-store.json"]
    assert [ch["name"] for ch in store.channels] == ["hook_main", "qywx_main", "tg_main"]

    route_main = store.route("route_main")
    route_scalar = store.route("route_scalar")
    route_disabled = store.route("route_disabled")
    assert route_main["channel_name"] == ["hook_main", "qywx_main"]
    assert route_main["bind_template"] == ["emby_movie"]
    assert route_scalar["channel_name"] == ["hook_main"]
    assert route_scalar["bind_template"] == ["custom_alert"]
    assert route_scalar["push_img"] == "https://example.invalid/assets/custom-cover.png"
    assert route_disabled["active"] is False

    # 2. 自定义模板不被默认模板覆写
    assert store.templates == meta["templates"]
    assert (tmp_path / "conf" / "notify_template.json").read_bytes() == meta["templates_bytes"]
    assert not (tmp_path / "conf" / "notify_template.json.bak").exists()

    # 3. 外观参数与本地背景图保留
    assert store.appearance == meta["appearance"]
    bg_path = store.appearance_background_path(meta["background_filename"])
    assert bg_path is not None and bg_path.read_bytes() == meta["background_bytes"]

    # 4. 插件双格式配置解码（Python literal + 标准 JSON）与自动迁移为标准 JSON/TEXT
    assert store.get_plugin_config("demo_legacy") == meta["plugin_configs"]["demo_legacy"]
    assert store.get_plugin_config("demo_json") == meta["plugin_configs"]["demo_json"]
    assert len(store.list_plugin_configs()) == 2
    migration_backups = list((tmp_path / "db").glob("main.db.backup-v1-to-v3-*"))
    assert len(migration_backups) == 1
    assert stat.S_IMODE(migration_backups[0].stat().st_mode) == 0o600
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        migrations = [
            (r["version"], r["name"])
            for r in db.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
        ]
        assert migrations == [
            (1, "baseline_0_6_x"),
            (2, "plugins_config_to_json"),
            (3, "task_runs_started_at_index"),
        ]
        plugin_cols = {row["name"]: row for row in db.execute("PRAGMA table_info(plugins)").fetchall()}
        assert plugin_cols["config"]["type"].upper() == "TEXT"
        for row in db.execute("SELECT plugin_id, config FROM plugins").fetchall():
            assert json.loads(row["config"]) == meta["plugin_configs"][row["plugin_id"]]

    # 5. 缓存、投递历史、汇总、任务与监控（含正反边界）零丢失
    assert _table_counts(store) == meta["table_counts"]
    assert len(store.recent_records()) == meta["initial_records_count"]
    stats = store.dashboard_stats()
    assert stats["success"] == meta["initial_summary"]["success"]
    assert stats["failed"] == meta["initial_summary"]["failed"]
    assert len(store.list_tasks()) == 2
    assert len(store.list_task_runs()) == 2

    monitors = {item["entity_key"]: item for item in store.list_monitors()}
    events = {item["entity_key"]: item for item in store.list_events("monitor")}
    assert monitors["nezha:node-01"]["status"] == "up"
    assert monitors["watchtower:nas01"]["name"] == "Watchtower · nas01"
    # PVE '最近任务状态：OK' 自愈为 healthy 且关闭对应 open 事件
    assert monitors["pve-backup:pve01"]["status"] == "healthy"
    assert events["pve-backup:pve01"]["status"] == "resolved"
    # PVE 真实失败含 hook/timeout 等关键字不得被误自愈
    assert monitors["pve-backup:pve02-hook"]["status"] == "error"
    assert events["pve-backup:pve02-hook"]["status"] == "open"
    assert monitors["pve-backup:pve03-timeout"]["status"] == "error"
    assert events["pve-backup:pve03-timeout"]["status"] == "open"

    # 6. 数据库与安全文件保持 0o600 权限
    assert stat.S_IMODE((tmp_path / "db" / "main.db").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "conf" / "security.json").stat().st_mode) == 0o600


def test_v0_6_21_pve_colon_and_substring_guard_boundaries(tmp_path):
    """补充验证半角冒号 ':OK' 自愈与 'token'/'broken' 子串不误修边界。"""
    build_v0_6_21_data_dir(tmp_path)
    now_str = "2026-01-01 08:00:00.000000"
    with sqlite3.connect(tmp_path / "db" / "main.db") as db:
        db.executemany(
            """INSERT INTO monitors
               (provider, entity_key, name, category, status, summary, metadata, last_checked_at, last_changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("pve", "pve-backup:half-colon", "pve-half", "backup", "error", "最近任务状态:OK", "{}", now_str, now_str),
                ("pve", "pve-backup:token-err", "pve-token", "backup", "error", "最近任务状态：token expired", "{}", now_str, now_str),
                ("pve", "pve-backup:broken-err", "pve-broken", "backup", "error", "最近任务状态：broken pipe", "{}", now_str, now_str),
            ],
        )
        db.execute(
            """INSERT INTO platform_events
               (domain, source, event_type, entity_key, severity, title, summary, status, created_at)
               VALUES ('monitor', 'pve', 'status_changed', 'pve-backup:half-colon', 'error', 'pve-half', '最近任务状态:OK', 'open', ?)""",
            (now_str,),
        )

    store = Store(tmp_path)
    monitors = {item["entity_key"]: item for item in store.list_monitors()}
    events = {item["entity_key"]: item for item in store.list_events("monitor")}
    assert monitors["pve-backup:half-colon"]["status"] == "healthy"
    assert events["pve-backup:half-colon"]["status"] == "resolved"
    assert monitors["pve-backup:token-err"]["status"] == "error"
    assert monitors["pve-backup:broken-err"]["status"] == "error"


def test_v0_6_21_delivery_queue_zero_loss_and_worker_drain(tmp_path, monkeypatch):
    """验证 5 种队列状态零丢失、processing 崩溃自愈、Worker 消费闭环与失败重推。"""
    meta = build_v0_6_21_data_dir(tmp_path)
    store = Store(tmp_path)

    # 启动时崩溃遗留 processing 必须自愈为 retry，5 条队列记录零丢失
    assert _status_counts(store) == {"pending": 1, "retry": 2, "sent": 1, "failed": 1}
    by_outbox = {item["outbox_id"]: item for item in store.delivery_status(limit=50)}
    assert by_outbox[meta["outbox_ids"]["processing"]]["status"] == "retry"
    assert by_outbox[meta["outbox_ids"]["processing"]]["attempts"] == 1
    assert by_outbox[meta["outbox_ids"]["pending"]]["push_img_url"] == "https://example.invalid/pending.png"
    assert by_outbox[meta["outbox_ids"]["pending"]]["push_link_url"] == "https://example.invalid/pending-link"

    delivered_outbox_ids: list[str] = []
    monkeypatch.setattr(
        worker_module,
        "send",
        lambda channel, item: delivered_outbox_ids.append(item["outbox_id"]),
    )
    worker = DeliveryWorker(store)

    while (item := store.claim_delivery()) is not None:
        worker._deliver(item)

    # 3 条未完成任务（pending + retry + 自愈 processing）100% 投递完成
    assert delivered_outbox_ids == [
        meta["outbox_ids"]["pending"],
        meta["outbox_ids"]["retry"],
        meta["outbox_ids"]["processing"],
    ]
    assert _status_counts(store) == {"sent": 4, "failed": 1}
    assert len(store.recent_records()) == meta["initial_records_count"] + 3
    stats = store.dashboard_stats()
    assert stats["success"] == meta["initial_summary"]["success"] + 3
    assert stats["failed"] == meta["initial_summary"]["failed"]

    # 历史 failed 记录经 retry_failed 重新入队并被成功投递
    failed_id = store.delivery_status(status="failed")[0]["id"]
    assert store.retry_failed(failed_id) is True
    assert store.delivery_status(status="retry")[0]["attempts"] == 0

    requeued = store.claim_delivery()
    assert requeued is not None and requeued["outbox_id"] == meta["outbox_ids"]["failed"]
    worker._deliver(requeued)

    assert _status_counts(store) == {"sent": 5}
    assert len(store.recent_records()) == meta["initial_records_count"] + 4
    final_stats = store.dashboard_stats()
    assert final_stats["success"] == meta["initial_summary"]["success"] + 4
    assert final_stats["failed"] == meta["initial_summary"]["failed"]


def test_v0_6_21_app_auth_and_api_continuity(tmp_path, monkeypatch):
    """验证挂载 0.6.21 数据卷后原密码登录、默认密码拒绝、各管理接口与重试接口连续性。"""
    monkeypatch.delenv("NH_USER", raising=False)
    monkeypatch.delenv("NH_PASSWORD", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)

    meta = build_v0_6_21_data_dir(tmp_path)
    app = create_app(tmp_path)
    client = TestClient(app)
    try:
        assert client.get("/api/admin/config").status_code == 401
        assert client.post(
            "/api/admin/login",
            json={"username": meta["username"], "password": "password"},
        ).status_code == 401

        login = client.post(
            "/api/admin/login",
            json={"username": meta["username"], "password": meta["password"]},
        )
        assert login.status_code == 200
        assert login.json()["authenticated"] is True
        assert login.json()["password_change_required"] is False

        cfg_resp = client.get("/api/admin/config")
        assert cfg_resp.status_code == 200
        assert len(cfg_resp.json()["channels"]) == 3
        assert len(cfg_resp.json()["routes"]) == 3

        tpl_resp = client.get("/api/admin/templates")
        assert tpl_resp.status_code == 200
        assert tpl_resp.json()["template"] == meta["templates"]

        app_resp = client.get("/api/admin/appearance")
        assert app_resp.status_code == 200
        assert app_resp.json() == meta["appearance"]

        bg_resp = client.get(meta["background_url"])
        assert bg_resp.status_code == 200
        assert bg_resp.content == meta["background_bytes"]

        deliveries_resp = client.get("/api/admin/deliveries")
        assert deliveries_resp.status_code == 200
        deliveries = deliveries_resp.json()
        assert len(deliveries) == 5

        records_resp = client.get("/api/admin/records")
        assert records_resp.status_code == 200
        assert len(records_resp.json()) == meta["initial_records_count"]

        monitors_resp = client.get("/api/admin/monitors")
        assert monitors_resp.status_code == 200
        monitor_items = {x["entity_key"]: x for x in monitors_resp.json()["items"]}
        assert monitor_items["pve-backup:pve01"]["status"] == "healthy"
        assert monitor_items["watchtower:nas01"]["name"] == "Watchtower · nas01"

        tasks_resp = client.get("/api/admin/tasks")
        assert tasks_resp.status_code == 200
        assert tasks_resp.json()["summary"]["total"] == 2
        assert len(tasks_resp.json()["runs"]) == 2

        export_resp = client.get("/api/admin/export")
        assert export_resp.status_code == 200
        exported = export_resp.json()
        assert len(exported["plugins"]) == 2

        for plugin_id, expected_cfg in meta["plugin_configs"].items():
            pcfg = client.get(f"/api/admin/plugins/{plugin_id}/config")
            assert pcfg.status_code == 200
            assert pcfg.json() == expected_cfg

        failed_id = next(item["id"] for item in deliveries if item["status"] == "failed")
        retry_resp = client.post(f"/api/admin/deliveries/{failed_id}/retry")
        assert retry_resp.status_code == 200
        assert retry_resp.json()["message"] == "queued"
        retried = next(item for item in client.get("/api/admin/deliveries").json() if item["id"] == failed_id)
        assert retried["status"] == "retry"
    finally:
        client.close()


def test_v0_6_21_repeated_restarts_are_idempotent(tmp_path):
    """验证连续 3 次重启 Store 与 create_app 完全幂等，不翻倍行数或破坏文件。"""
    meta = build_v0_6_21_data_dir(tmp_path)

    for _ in range(3):
        store = Store(tmp_path)
        create_app(tmp_path)
        assert _table_counts(store) == meta["table_counts"]
        assert (tmp_path / "conf" / "notify_template.json").read_bytes() == meta["templates_bytes"]
        assert (tmp_path / "conf" / "appearance.json").read_bytes() == meta["appearance_bytes"]
        assert (tmp_path / "conf" / "security.json").read_bytes() == meta["security_bytes"]
        assert _status_counts(store) == {"pending": 1, "retry": 2, "sent": 1, "failed": 1}
        assert len(list((tmp_path / "db").glob("main.db.backup-v1-to-v3-*"))) == 1
        with store.connect() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA user_version").fetchone()[0] == 3
            assert [
                r["version"]
                for r in db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            ] == [1, 2, 3]


def test_v0_6_21_legacy_validator_and_atomic_migrator_zero_loss(tmp_path):
    """验证 validate_legacy_data 与 migrate_legacy_data 对 0.6.21 样本端到端零丢数迁移。"""
    validator = _load_script_module("validate_legacy_data", "scripts/validate_legacy_data.py")
    migrator = _load_script_module("migrate_legacy_data", "scripts/migrate_legacy_data.py")

    source = tmp_path / "legacy_source"
    destination = tmp_path / "migrated_target"
    meta = build_v0_6_21_data_dir(source)
    Store(destination)

    validation = validator.validate(source)
    assert validation["errors"] == []
    assert validation["warnings"] == []
    assert validation["channels"] == 3
    assert validation["routes"] == 3
    assert validation["plugins"] == 1

    result = migrator.migrate(source, destination, stamp="v0621")
    assert result["channels"] == 3
    assert result["routes"] == 3
    assert result["plugins"] == 1
    backup_dir = Path(result["backup"])
    assert backup_dir.name == "migrated_target.backup-v0621"
    assert backup_dir.is_dir()

    migrated = Store(destination)
    assert migrated.route("route_scalar")["channel_name"] == ["hook_main"]
    assert migrated.route("route_scalar")["bind_template"] == ["custom_alert"]
    assert migrated.templates == meta["templates"]
    assert migrated.appearance == meta["appearance"]
    assert migrated.appearance_background_path(meta["background_filename"]).read_bytes() == meta["background_bytes"]
    assert (destination / "conf" / "security.json").read_bytes() == meta["security_bytes"]
    assert migrated.get_plugin_config("demo_legacy") == meta["plugin_configs"]["demo_legacy"]
    assert migrated.get_plugin_config("demo_json") == meta["plugin_configs"]["demo_json"]
    assert _table_counts(migrated) == meta["table_counts"]
    assert _status_counts(migrated) == {"pending": 1, "retry": 2, "sent": 1, "failed": 1}
    with migrated.connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
