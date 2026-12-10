"""主配置文件 `config.json` 分域仓储。"""

import json
import threading
from pathlib import Path

from .common import _normalise_config, atomic_write_json_with_backup


class ConfigRepo:
    """负责 `config.json` 的初始化、校验、原子保存与只读视图查询。"""

    def __init__(self, config_path: Path, lock=None):
        self.config_path = Path(config_path)
        self._lock = lock or threading.Lock()

    def prepare(self):
        """确保 `config.json` 存在并保持 `0o600` 权限。"""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists():
            self.config_path.write_text(
                json.dumps(
                    {
                        "app": {
                            "app_name": "Notify Router",
                            "site_url": "",
                            "record_retention_days": 90,
                        },
                        "channels": [],
                        "routes": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        self.config_path.chmod(0o600)

    @property
    def config(self):
        """加锁读取并规范化当前配置。"""
        with self._lock:
            return _normalise_config(json.loads(self.config_path.read_text(encoding="utf-8")))

    def save(self, config):
        """校验后加锁原子保存配置并生成 `.json.bak` 备份。"""
        self.validate(config)
        with self._lock:
            atomic_write_json_with_backup(self.config_path, config)

    @staticmethod
    def validate(config):
        """校验配置结构、通道名称唯一性、路由 ID 唯一性及引用完整性。"""
        if (
            not isinstance(config, dict)
            or not isinstance(config.get("app"), dict)
            or not isinstance(config.get("channels"), list)
            or not isinstance(config.get("routes"), list)
        ):
            raise ValueError("config must contain app, channels and routes")
        _normalise_config(config)
        channel_names = [x.get("name") for x in config["channels"] if isinstance(x, dict)]
        route_ids = [x.get("route_id") for x in config["routes"] if isinstance(x, dict)]
        if (
            len(channel_names) != len(config["channels"])
            or None in channel_names
            or len(channel_names) != len(set(channel_names))
        ):
            raise ValueError("channel names must be present and unique")
        if (
            len(route_ids) != len(config["routes"])
            or None in route_ids
            or len(route_ids) != len(set(route_ids))
        ):
            raise ValueError("route ids must be present and unique")
        channel_name_set = set(channel_names)
        missing = {
            name
            for route in config["routes"]
            for name in (route.get("channel_name") or [])
            if name not in channel_name_set
        }
        if missing:
            raise ValueError(f"routes reference missing channels: {sorted(missing)}")
        return True

    @property
    def channels(self):
        return self.config.get("channels", [])

    @property
    def routes(self):
        return self.config.get("routes", [])

    @property
    def site_url(self):
        return str(self.config.get("app", {}).get("site_url") or "")

    def channel(self, name):
        return next((x for x in self.channels if x.get("name") == name), None)

    def route(self, route_id):
        return next((x for x in self.routes if x.get("route_id") == route_id), None)
