"""平台事件、监控状态与插件任务执行记录分域仓储。"""

import json
import time

from .common import localnow, redact_secret_text


class PlatformRepo:
    """负责 `monitors`、`platform_events`、`platform_tasks` 与 `task_runs` 数据操作。"""

    def __init__(self, connect):
        self._connect = connect

    def record_event(self, domain, source, event_type, entity_key, severity, title, summary, status="open"):
        now = localnow()
        with self._connect() as db:
            cursor = db.execute(
                """INSERT INTO platform_events
                   (domain, source, event_type, entity_key, severity, title, summary, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    domain,
                    source,
                    event_type,
                    entity_key,
                    severity,
                    str(title),
                    redact_secret_text(summary)[:2000],
                    status,
                    now,
                ),
            )
            return cursor.lastrowid

    def update_monitor(self, provider, entity_key, name, category, status, summary="", metadata=None):
        now = localnow()
        payload = json.dumps(metadata or {}, ensure_ascii=False)
        with self._connect() as db:
            previous = db.execute(
                "SELECT status FROM monitors WHERE entity_key=?", (entity_key,)
            ).fetchone()
            changed = not previous or previous[0] != status
            db.execute(
                """INSERT INTO monitors
                   (provider, entity_key, name, category, status, summary, metadata, last_checked_at, last_changed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(entity_key) DO UPDATE SET
                     provider=excluded.provider, name=excluded.name, category=excluded.category,
                     status=excluded.status, summary=excluded.summary, metadata=excluded.metadata,
                     last_checked_at=excluded.last_checked_at,
                     last_changed_at=CASE WHEN monitors.status<>excluded.status THEN excluded.last_changed_at ELSE monitors.last_changed_at END""",
                (
                    provider,
                    entity_key,
                    name,
                    category,
                    status,
                    redact_secret_text(summary)[:1000],
                    payload,
                    now,
                    now,
                ),
            )
        if changed:
            unhealthy = status in {"down", "error", "warning"}
            severity = "error" if status in {"down", "error"} else "warning" if status == "warning" else "info"
            self.record_event(
                "monitor",
                provider,
                "status_changed",
                entity_key,
                severity,
                name,
                summary,
                "open" if unhealthy else "resolved",
            )

    def list_monitors(self):
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM monitors ORDER BY status IN ('down','error') DESC, name"
                )
            ]

    def list_events(self, domain=None, limit=100):
        with self._connect() as db:
            if domain:
                rows = db.execute(
                    "SELECT * FROM platform_events WHERE domain=? ORDER BY id DESC LIMIT ?",
                    (domain, limit),
                )
            else:
                rows = db.execute(
                    "SELECT * FROM platform_events ORDER BY id DESC LIMIT ?", (limit,)
                )
            return [dict(row) for row in rows]

    def register_task(self, task_id, plugin_id, name, category, schedule, enabled_value=True):
        now = localnow()
        with self._connect() as db:
            db.execute(
                """INSERT INTO platform_tasks (task_id, plugin_id, name, category, schedule, enabled, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET plugin_id=excluded.plugin_id, name=excluded.name,
                     category=excluded.category, schedule=excluded.schedule, enabled=excluded.enabled, updated_at=excluded.updated_at""",
                (task_id, plugin_id, name, category, schedule, int(bool(enabled_value)), now),
            )

    def prune_plugin_tasks(self, plugin_id, active_task_ids):
        active = list(dict.fromkeys(active_task_ids or []))
        with self._connect() as db:
            if active:
                placeholders = ",".join("?" for _ in active)
                db.execute(
                    f"DELETE FROM platform_tasks WHERE plugin_id=? AND task_id NOT IN ({placeholders})",
                    (plugin_id, *active),
                )
            else:
                db.execute("DELETE FROM platform_tasks WHERE plugin_id=?", (plugin_id,))

    def start_task_run(self, task_id):
        now = localnow()
        with self._connect() as db:
            db.execute(
                "UPDATE platform_tasks SET last_status='running', last_started_at=?, updated_at=? WHERE task_id=?",
                (now, now, task_id),
            )
            return db.execute(
                "INSERT INTO task_runs (task_id,status,started_at) VALUES (?,'running',?)",
                (task_id, now),
            ).lastrowid

    def finish_task_run(self, task_id, run_id, started, error=None):
        now = localnow()
        duration = max(0, int((time.time() - started) * 1000))
        status = "failed" if error else "success"
        safe_error = redact_secret_text(error)[:2000] if error else ""
        with self._connect() as db:
            db.execute(
                "UPDATE task_runs SET status=?, finished_at=?, duration_ms=?, error=? WHERE id=?",
                (status, now, duration, safe_error, run_id),
            )
            db.execute(
                "UPDATE platform_tasks SET last_status=?, last_finished_at=?, updated_at=? WHERE task_id=?",
                (status, now, now, task_id),
            )

    def list_tasks(self):
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute("SELECT * FROM platform_tasks ORDER BY plugin_id, name")
            ]

    def list_task_runs(self, limit=100):
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute("SELECT * FROM task_runs ORDER BY id DESC LIMIT ?", (limit,))
            ]
