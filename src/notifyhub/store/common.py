"""存储包通用常量、脱敏与格式化辅助工具。"""

import json
import re
import shutil
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2.sandbox import SandboxedEnvironment

_jinja = SandboxedEnvironment(autoescape=False)
_appearance_background_re = re.compile(
    r"^/api/appearance/background/([0-9a-f]{64}\.(?:png|jpg|webp|gif|avif))$"
)
_appearance_defaults = {
    "appearance_background": "",
    "appearance_background_url": "",
    "appearance_backgrounds": [],
    "appearance_glass_opacity": 50,
    "appearance_glass_brightness": 45,
    "appearance_glass_blur": 10,
    "appearance_mask_opacity": 50,
}


def default_templates():
    """读取内置默认通知模板列表。"""
    try:
        raw = files("notifyhub").joinpath("emby_templates.json").read_text(encoding="utf-8")
        value = json.loads(raw)
        templates = value.get("template", [])
        return templates if isinstance(templates, list) else []
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return []


def redact_secret_text(value):
    """对文本中的 Bot Token、密钥参数和 Bearer 凭据做脱敏处理。"""
    text = str(value or "")
    text = re.sub(r"(?i)(/bot)[^/\s\"']+", r"\1••••••", text)
    text = re.sub(
        r"(?i)(access_token|corpsecret|secret|api_key|apikey|token|password|key)=([^&\s\"']+)",
        r"\1=••••••",
        text,
    )
    return re.sub(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+", r"\1••••••", text)


def localnow():
    """返回 Asia/Shanghai 本地时间字符串（无时区后缀）。"""
    return datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None).isoformat(
        sep=" ", timespec="microseconds"
    )


def enabled(value):
    """判断配置开关值是否表示启用。"""
    return value is True or str(value).lower() in {"1", "true", "yes", "on"}


def _name_list(value):
    """将标量或序列配置字段统一规范化为字符串列表。"""
    if isinstance(value, (list, tuple)):
        values = value
    elif value is None or value == "":
        values = []
    else:
        values = [value]
    return [str(item) for item in values if item is not None and item != ""]


def _normalise_config(config):
    """规范化路由中的通道与绑定模板列表字段。"""
    routes = config.get("routes") if isinstance(config, dict) else None
    if not isinstance(routes, list):
        return config
    for route in routes:
        if isinstance(route, dict):
            for key in ("channel_name", "bind_template"):
                if key in route:
                    route[key] = _name_list(route[key])
    return config


def atomic_write_json_with_backup(target: Path, payload):
    """原子写入 JSON 文件并保留 `.json.bak` 备份与 `0o600` 权限。"""
    temp = target.with_suffix(".json.tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.chmod(0o600)
        if target.exists():
            shutil.copy2(target, target.with_suffix(".json.bak"))
        temp.replace(target)
        target.chmod(0o600)
    finally:
        temp.unlink(missing_ok=True)
