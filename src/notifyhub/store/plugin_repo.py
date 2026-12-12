"""插件数据库表 `plugins` 分域仓储（统一标准 JSON 写入并保留旧格式只读兼容兜底）。"""

import ast
import json

from .common import localnow


class PluginRepo:
    """负责插件配置表标准 JSON 读写、导出导入校验与历史格式兼容解析。"""

    def __init__(self, connect):
        self._connect = connect

    @staticmethod
    def _parse_config(raw):
        try:
            parsed = json.loads(raw or "{}")
        except (json.JSONDecodeError, TypeError):
            try:
                parsed = ast.literal_eval(raw or "{}")
            except (ValueError, SyntaxError):
                parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    def get_plugin_data(self, plugin_id):
        with self._connect() as db:
            row = db.execute("SELECT * FROM plugins WHERE plugin_id=?", (plugin_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["config"] = self._parse_config(data.get("config"))
        return data

    def get_plugin_config(self, plugin_id):
        data = self.get_plugin_data(plugin_id)
        return dict(data.get("config") or {}) if data else {}

    def save_plugin_config(self, plugin_id, plugin_name, config, status=1):
        now = localnow()
        payload = json.dumps(config or {}, ensure_ascii=False)
        with self._connect() as db:
            db.execute(
                """INSERT INTO plugins
                   (plugin_id, plugin_name, config, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(plugin_id) DO UPDATE SET
                     plugin_name=excluded.plugin_name,
                     config=excluded.config,
                     status=excluded.status,
                     updated_at=excluded.updated_at""",
                (plugin_id, plugin_name, payload, int(bool(status)), now, now),
            )

    def list_plugin_configs(self):
        with self._connect() as db:
            rows = [
                dict(row)
                for row in db.execute(
                    "SELECT plugin_id, plugin_name, config, status FROM plugins ORDER BY plugin_id"
                )
            ]
        return [
            {
                "plugin_id": row["plugin_id"],
                "plugin_name": row["plugin_name"],
                "config": self._parse_config(row["config"]),
                "status": int(row["status"]),
            }
            for row in rows
        ]

    @staticmethod
    def validate_plugin_configs(configs):
        if configs is None:
            return True
        if not isinstance(configs, list):
            raise ValueError("plugins must be a list")
        plugin_ids = [item.get("plugin_id") for item in configs if isinstance(item, dict)]
        plugin_names = [item.get("plugin_name") for item in configs if isinstance(item, dict)]
        if (
            len(plugin_ids) != len(configs)
            or any(not value for value in plugin_ids)
            or len(plugin_ids) != len(set(plugin_ids))
        ):
            raise ValueError("plugin ids must be present and unique")
        if any(not value for value in plugin_names) or len(plugin_names) != len(set(plugin_names)):
            raise ValueError("plugin names must be present and unique")
        if any(not isinstance(item.get("config"), dict) for item in configs):
            raise ValueError("plugin config must be an object")
        return True

    def save_plugin_configs(self, configs):
        self.validate_plugin_configs(configs)
        if configs is None:
            return
        now = localnow()
        with self._connect() as db:
            for item in configs:
                db.execute(
                    """INSERT INTO plugins
                       (plugin_id, plugin_name, config, status, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(plugin_id) DO UPDATE SET
                         plugin_name=excluded.plugin_name,
                         config=excluded.config,
                         status=excluded.status,
                         updated_at=excluded.updated_at""",
                    (
                        item["plugin_id"],
                        item["plugin_name"],
                        json.dumps(item["config"] or {}, ensure_ascii=False),
                        int(bool(item.get("status", 1))),
                        now,
                        now,
                    ),
                )
