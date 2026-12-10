"""0.6.21 旧版完整数据卷脱敏夹具构造器（纯标准库落盘，不依赖 Store 写接口）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# 合法 1x1 RGBA PNG 字节流，确保通过 AppearanceRepo.image_extension 魔数与尺寸校验。
_PNG_1X1_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)

_DEFAULT_ADMIN_USER = "admin"
_DEFAULT_LEGACY_PASSWORD = "legacy-admin-pass-0621"
_DEFAULT_SESSION_SECRET = "demo-session-secret-0621"
_PBKDF2_ITERATIONS = 310_000
_PBKDF2_SALT = hashlib.sha256(b"notify-router-v0621-fixture-salt").digest()[:16]

_V0_6_21_DDL = """
CREATE TABLE cache (
    id INTEGER PRIMARY KEY,
    namespace VARCHAR(255) NOT NULL,
    "key" VARCHAR(255) NOT NULL UNIQUE,
    value TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
);
CREATE TABLE notify_daily_summary (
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
CREATE TABLE notify_records (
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
CREATE INDEX idx_deliveries_ready
    ON deliveries(status, next_attempt_at, id);
CREATE TABLE platform_events (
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
CREATE INDEX idx_platform_events_domain_created
    ON platform_events(domain, id DESC);
CREATE TABLE monitors (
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
CREATE TABLE platform_tasks (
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
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_task_runs_task_id ON task_runs(task_id, id DESC);
"""


def _deterministic_pbkdf2_hash(password: str) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        _PBKDF2_SALT,
        _PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${_PBKDF2_SALT.hex()}${digest.hex()}"


def _write_json(path: Path, payload: object, mode: int = 0o600) -> bytes:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.write_bytes(raw)
    path.chmod(mode)
    return raw


def build_v0_6_21_data_dir(target_dir: Path, *, now: float | None = None) -> dict:
    """在 target_dir 下确定性构建 0.6.21 完整脱敏数据卷并返回预期基线元数据。"""
    root = Path(target_dir)
    conf_dir = root / "conf"
    db_dir = root / "db"
    backgrounds_dir = root / "backgrounds"
    plugin_dir = root / "plugins" / "demo_legacy"
    for directory in (conf_dir, db_dir, backgrounds_dir, plugin_dir):
        directory.mkdir(parents=True, exist_ok=True)

    epoch = time.time() if now is None else float(now)
    shanghai_now = datetime.fromtimestamp(epoch, ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    now_str = shanghai_now.isoformat(sep=" ", timespec="microseconds")
    prev_day = (shanghai_now - timedelta(days=1)).strftime("%Y-%m-%d")
    prev_str = (shanghai_now - timedelta(days=1)).isoformat(sep=" ", timespec="microseconds")

    # 1. conf/config.json（覆盖列表路由、旧标量路由、停用路由与自定义 push_img）
    config_payload = {
        "app": {
            "app_name": "NotifyHub 0.6.21",
            "site_url": "https://notify.example.invalid",
            "record_retention_days": 90,
            "plugin_sources": ["https://example.invalid/plugin-store.json"],
        },
        "channels": [
            {
                "name": "hook_main",
                "type": "webhook",
                "config": {"webhook_url": "http://127.0.0.1:9/webhook-main"},
                "enabled": True,
            },
            {
                "name": "qywx_main",
                "type": "qywx",
                "config": {
                    "corpid": "demo-corpid",
                    "corpsecret": "demo-corpsecret",
                    "agentid": "1000001",
                    "touser": "@all",
                },
                "enabled": True,
            },
            {
                "name": "tg_main",
                "type": "telegram",
                "config": {"bot_token": "demo-bot-token", "chat_id": "100001"},
                "enabled": True,
            },
        ],
        "routes": [
            {
                "route_id": "route_main",
                "route_name": "主通知路由",
                "channel_name": ["hook_main", "qywx_main"],
                "bind_template": ["emby_movie"],
                "active": True,
            },
            {
                "route_id": "route_scalar",
                "route_name": "标量旧路由",
                "channel_name": "hook_main",
                "bind_template": "custom_alert",
                "push_img": "https://example.invalid/assets/custom-cover.png",
                "active": True,
            },
            {
                "route_id": "route_disabled",
                "route_name": "停用备用路由",
                "channel_name": ["tg_main"],
                "bind_template": [],
                "active": False,
            },
        ],
    }
    _write_json(conf_dir / "config.json", config_payload)

    # 2. conf/notify_template.json（验证启动绝不覆写管理员自定义模板）
    templates_payload = {
        "template": [
            {
                "name": "custom_alert",
                "type": "Custom.Alert",
                "title": "[旧版告警] {{ title }}",
                "content": "来源：{{ source | default('legacy') }}\n详情：{{ body }}",
            },
            {
                "name": "emby_movie",
                "type": "Emby.LibraryNewMovie",
                "title": "[自定义电影入库] {{ item_name }}",
                "content": "保留旧版自定义模板内容：{{ item_name }}",
            },
        ]
    }
    templates_raw = _write_json(conf_dir / "notify_template.json", templates_payload)

    # 3. backgrounds/<sha256>.png 与 conf/appearance.json
    bg_filename = f"{hashlib.sha256(_PNG_1X1_BYTES).hexdigest()}.png"
    bg_path = backgrounds_dir / bg_filename
    bg_path.write_bytes(_PNG_1X1_BYTES)
    bg_path.chmod(0o600)
    bg_url = f"/api/appearance/background/{bg_filename}"
    appearance_payload = {
        "appearance_background": bg_url,
        "appearance_background_url": "",
        "appearance_backgrounds": [bg_url],
        "appearance_glass_opacity": 68,
        "appearance_glass_brightness": 45,
        "appearance_glass_blur": 16,
        "appearance_mask_opacity": 50,
    }
    appearance_raw = _write_json(conf_dir / "appearance.json", appearance_payload)

    # 4. conf/security.json（真实可校验 PBKDF2-SHA256 哈希 + 0o600 权限）
    security_payload = {
        "password_hash": _deterministic_pbkdf2_hash(_DEFAULT_LEGACY_PASSWORD),
        "password_changed_at": 1735689600,
        "session_version": 2,
        "session_secret": _DEFAULT_SESSION_SECRET,
    }
    security_raw = _write_json(conf_dir / "security.json", security_payload, mode=0o600)

    # 5. plugins/demo_legacy/（合法插件目录 + 脱敏清单 + 受支持模块导入）
    manifest_payload = {
        "id": "demo_legacy",
        "name": "Demo Legacy Plugin",
        "description": "0.6.21 兼容基线示例插件",
        "version": "0.6.21",
        "path": "/demo_legacy",
        "capabilities": ["notify.action"],
        "public_paths": ["chat"],
        "configField": [
            {
                "fieldName": "api_key",
                "fieldType": "string",
                "label": "API Key",
                "defaultValue": "",
            },
            {
                "fieldName": "route_id",
                "fieldType": "string",
                "label": "通知路由",
                "defaultValue": "",
            },
        ],
    }
    _write_json(plugin_dir / "manifest.json", manifest_payload)
    (plugin_dir / "__init__.py").write_text(
        '"""0.6.21 基线兼容示例插件入口。"""\n\n'
        "from fastapi import APIRouter\n"
        "from notifyhub.plugins.common import after_setup\n"
        "from notifyhub.plugins.utils import get_plugin_config\n\n"
        "router = APIRouter()\n\n\n"
        "@router.post('/demo_legacy/chat')\n"
        "def demo_chat():\n"
        "    return {'ok': True, 'has_config': bool(get_plugin_config('demo_legacy'))}\n\n\n"
        "@after_setup\n"
        "async def _on_setup():\n"
        "    return None\n",
        encoding="utf-8",
    )

    # 6. db/main.db（原始 SQLite DDL + INSERT 覆盖全部 10 张表）
    db_path = db_dir / "main.db"
    db = sqlite3.connect(db_path)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(_V0_6_21_DDL)

        # 6.1 cache
        db.executemany(
            'INSERT INTO cache (namespace, "key", value, created_at, updated_at) VALUES (?, ?, ?, ?, ?)',
            [
                ("chatbot", "chatbot:demo_user", '[{"role": "user", "content": "hi"}]', prev_str, prev_str),
                ("demo_legacy", "demo_legacy:cursor", "42", prev_str, prev_str),
            ],
        )

        # 6.2 notify_daily_summary & notify_records
        db.executemany(
            """INSERT INTO notify_daily_summary
               (date, route_id, route_name, channel_name, success_count, fail_count, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (prev_day, "route_main", "主通知路由", "hook_main", 2, 1, prev_str, prev_str),
                (prev_day, "route_scalar", "标量旧路由", "hook_main", 1, 0, prev_str, prev_str),
            ],
        )
        db.executemany(
            """INSERT INTO notify_records
               (route_id, route_name, channel_name, msg_title, msg_content, push_time, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("route_main", "主通知路由", "hook_main", "历史已送达", "历史成功正文", prev_str, 1, prev_str, prev_str),
                ("route_main", "主通知路由", "hook_main", "历史已失败", "历史失败正文", prev_str, 0, prev_str, prev_str),
            ],
        )

        # 6.3 plugins（同时覆盖 Python literal 字典字符串与标准 JSON 字符串）
        legacy_literal_cfg = "{'api_key': 'demo-legacy-key', 'enabled': True, 'retries': 3}"
        standard_json_cfg = '{"route_id": "route_main", "interval": 15}'
        db.executemany(
            """INSERT INTO plugins
               (plugin_id, plugin_name, config, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("demo_legacy", "Demo Legacy Plugin", legacy_literal_cfg, 1, prev_str, prev_str),
                ("demo_json", "Demo JSON Plugin", standard_json_cfg, 1, prev_str, prev_str),
            ],
        )

        # 6.4 outbox & deliveries（完整覆盖 5 种投递状态）
        outbox_rows = [
            (
                "ob_0621_pending",
                "route_main",
                "主通知路由",
                "待投递消息",
                "待投递内容",
                "https://example.invalid/pending.png",
                "https://example.invalid/pending-link",
                "pending",
                now_str,
                now_str,
            ),
            (
                "ob_0621_retry",
                "route_scalar",
                "标量旧路由",
                "待重试消息",
                "待重试内容",
                "https://example.invalid/assets/custom-cover.png",
                None,
                "pending",
                now_str,
                now_str,
            ),
            (
                "ob_0621_processing",
                "route_main",
                "主通知路由",
                "崩溃遗留处理中消息",
                "崩溃遗留内容",
                None,
                None,
                "pending",
                now_str,
                now_str,
            ),
            (
                "ob_0621_sent",
                "route_main",
                "主通知路由",
                "历史已送达",
                "历史成功正文",
                None,
                None,
                "sent",
                prev_str,
                prev_str,
            ),
            (
                "ob_0621_failed",
                "route_main",
                "主通知路由",
                "历史已失败",
                "历史失败正文",
                None,
                None,
                "failed",
                prev_str,
                prev_str,
            ),
        ]
        db.executemany(
            """INSERT INTO outbox
               (id, route_id, route_name, title, content, push_img_url, push_link_url, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            outbox_rows,
        )

        delivery_rows = [
            ("ob_0621_pending", "hook_main", "pending", 0, epoch - 30.0, "", now_str, now_str),
            ("ob_0621_retry", "hook_main", "retry", 1, epoch - 15.0, "temporary timeout", now_str, now_str),
            ("ob_0621_processing", "qywx_main", "processing", 1, epoch - 5.0, "", now_str, now_str),
            ("ob_0621_sent", "hook_main", "sent", 1, epoch - 86400.0, "", prev_str, prev_str),
            ("ob_0621_failed", "hook_main", "failed", 5, epoch - 86400.0, "upstream 502", prev_str, prev_str),
        ]
        db.executemany(
            """INSERT INTO deliveries
               (outbox_id, channel_name, status, attempts, next_attempt_at, last_error, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            delivery_rows,
        )

        # 6.5 monitors & platform_events（常规 + PVE 待自愈 + PVE 真实失败对照 + Watchtower 无前缀）
        db.executemany(
            """INSERT INTO monitors
               (provider, entity_key, name, category, status, summary, metadata, last_checked_at, last_changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("nezha", "nezha:node-01", "sg-edge-01", "host", "up", "节点在线", '{"region": "sg"}', prev_str, prev_str),
                ("pve", "pve-backup:pve01", "pve01", "backup", "error", "最近任务状态：OK", "{}", prev_str, prev_str),
                ("pve", "pve-backup:pve02-hook", "pve02", "backup", "error", "最近任务状态：backup failed (hook)", "{}", prev_str, prev_str),
                ("pve", "pve-backup:pve03-timeout", "pve03", "backup", "error", "最近任务状态：timeout", "{}", prev_str, prev_str),
                ("watchtower", "watchtower:nas01", "nas01", "container", "healthy", "已接收容器更新检查结果", "{}", prev_str, prev_str),
            ],
        )
        db.executemany(
            """INSERT INTO platform_events
               (domain, source, event_type, entity_key, severity, title, summary, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("monitor", "pve", "status_changed", "pve-backup:pve01", "error", "pve01", "最近任务状态：OK", "open", prev_str),
                ("monitor", "pve", "status_changed", "pve-backup:pve02-hook", "error", "pve02", "最近任务状态：backup failed (hook)", "open", prev_str),
                ("monitor", "pve", "status_changed", "pve-backup:pve03-timeout", "error", "pve03", "最近任务状态：timeout", "open", prev_str),
                ("monitor", "nezha", "status_changed", "nezha:node-01", "info", "sg-edge-01", "节点在线", "resolved", prev_str),
            ],
        )

        # 6.6 platform_tasks & task_runs
        db.executemany(
            """INSERT INTO platform_tasks
               (task_id, plugin_id, name, category, schedule, enabled, last_status, last_started_at, last_finished_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("demo_legacy:sync", "demo_legacy", "Legacy Sync", "scheduled", "*/5 * * * *", 1, "success", prev_str, prev_str, prev_str),
                ("demo_json:cleanup", "demo_json", "Daily Cleanup", "scheduled", "0 3 * * *", 0, "failed", prev_str, prev_str, prev_str),
            ],
        )
        db.executemany(
            """INSERT INTO task_runs
               (task_id, status, started_at, finished_at, duration_ms, error)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("demo_legacy:sync", "success", prev_str, prev_str, 185, ""),
                ("demo_json:cleanup", "failed", prev_str, prev_str, 420, "upstream timeout"),
            ],
        )
        db.commit()
    finally:
        db.close()
    db_path.chmod(0o600)

    return {
        "username": _DEFAULT_ADMIN_USER,
        "password": _DEFAULT_LEGACY_PASSWORD,
        "session_secret": _DEFAULT_SESSION_SECRET,
        "session_version": 2,
        "background_filename": bg_filename,
        "background_url": bg_url,
        "background_bytes": _PNG_1X1_BYTES,
        "templates_bytes": templates_raw,
        "appearance_bytes": appearance_raw,
        "security_bytes": security_raw,
        "templates": templates_payload["template"],
        "appearance": appearance_payload,
        "plugin_configs": {
            "demo_legacy": {"api_key": "demo-legacy-key", "enabled": True, "retries": 3},
            "demo_json": {"route_id": "route_main", "interval": 15},
        },
        "outbox_ids": {
            "pending": "ob_0621_pending",
            "retry": "ob_0621_retry",
            "processing": "ob_0621_processing",
            "sent": "ob_0621_sent",
            "failed": "ob_0621_failed",
        },
        "history_date": prev_day,
        "initial_summary": {"success": 3, "failed": 1},
        "initial_records_count": 2,
        "table_counts": {
            "cache": 2,
            "notify_daily_summary": 2,
            "notify_records": 2,
            "plugins": 2,
            "outbox": 5,
            "deliveries": 5,
            "monitors": 5,
            "platform_events": 4,
            "platform_tasks": 2,
            "task_runs": 2,
        },
    }
