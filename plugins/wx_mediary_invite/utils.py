import os
import time
from pathlib import Path
from typing import Any

from notifyhub.plugins.utils import get_plugin_config


PLUGIN_ID = "wx-mediary-invite"
MAX_COUNT_LIMIT = 20
MIN_HOURS = 1
MAX_HOURS = 720  # Mediary 后端限制：1 小时到 30 天


def _split(value: Any) -> list[str]:
    text = str(value or "").replace("，", ",").replace("|", ",")
    return [part.strip() for part in text.split(",") if part.strip()]


def _int(value: Any, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def data_dir() -> Path:
    return Path(os.environ.get("PLUGIN_DATA_DIR") or (Path(os.environ.get("WORKDIR") or "/data") / "plugin-data" / PLUGIN_ID))


class MediaryInviteConfig:
    PLUGIN_ID = PLUGIN_ID

    def __init__(self):
        self._cache: dict[str, Any] | None = None
        self._fetched_at = 0.0

    def _values(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._cache is None or now - self._fetched_at >= 15:
            self._cache = get_plugin_config(self.PLUGIN_ID) or {}
            self._fetched_at = now
        return self._cache

    def get(self, key: str, default: Any = "") -> Any:
        value = self._values().get(key, default)
        return default if value is None else value

    def _str(self, key: str, default: str = "") -> str:
        return str(self.get(key) or default).strip()

    @property
    def allowed_users(self) -> list[str]:
        return _split(self.get("allowed_users"))

    @property
    def default_hours(self) -> int:
        return min(MAX_HOURS, max(MIN_HOURS, _int(self.get("default_hours"), 72)))

    @property
    def max_count(self) -> int:
        return min(MAX_COUNT_LIMIT, max(1, _int(self.get("max_count"), 10)))

    @property
    def site_name(self) -> str:
        return self._str("site_name", "Mediary")

    @property
    def base_url(self) -> str:
        return self._str("mediary_base_url").rstrip("/")

    @property
    def token(self) -> str:
        return self._str("mediary_token")

    @property
    def server_url(self) -> str:
        return self._str("server_url").rstrip("/")

    @property
    def card_template(self) -> str:
        return str(self.get("card_template") or "").strip()

    @property
    def qywx_base_url(self) -> str:
        return self._str("qywx_base_url", "https://qyapi.weixin.qq.com").rstrip("/")

    @property
    def sCorpID(self) -> str:
        return self._str("sCorpID")

    @property
    def sCorpsecret(self) -> str:
        return self._str("sCorpsecret")

    @property
    def sAgentid(self) -> str:
        return self._str("sAgentid")

    @property
    def sToken(self) -> str:
        return self._str("sToken")

    @property
    def sEncodingAESKey(self) -> str:
        return self._str("sEncodingAESKey")


config = MediaryInviteConfig()
