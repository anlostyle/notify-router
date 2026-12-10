"""控制台外观配置 `appearance.json` 与实例背景图库分域仓储。"""

import hashlib
import json
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .common import _appearance_background_re, _appearance_defaults


class AppearanceRepo:
    """负责实例外观设置与本地背景图库（上限 5MB、最多保留 20 张）的读写。"""

    def __init__(self, appearance_path: Path, backgrounds_dir: Path, lock=None):
        self.appearance_path = Path(appearance_path)
        self.backgrounds_dir = Path(backgrounds_dir)
        self._lock = lock or threading.RLock()

    @staticmethod
    def appearance_number(value, default):
        try:
            return max(0, min(100, int(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def appearance_remote_url(value):
        value = str(value or "").strip()
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            return (
                value
                if parsed.scheme in {"http", "https"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                else ""
            )
        except ValueError:
            return ""

    @property
    def appearance(self):
        """读取并清理无效/已删除背景图引用后的实例外观设置。"""
        with self._lock:
            try:
                saved = json.loads(self.appearance_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                saved = {}
            if not isinstance(saved, dict):
                saved = {}
            values = dict(_appearance_defaults)
            backgrounds = []
            saved_backgrounds = saved.get("appearance_backgrounds", [])
            if not isinstance(saved_backgrounds, list):
                saved_backgrounds = []
            for value in saved_backgrounds:
                match = _appearance_background_re.fullmatch(str(value or ""))
                if match and (self.backgrounds_dir / match.group(1)).is_file() and value not in backgrounds:
                    backgrounds.append(value)
            values["appearance_backgrounds"] = backgrounds[-20:]
            selected = str(saved.get("appearance_background") or "")
            values["appearance_background"] = (
                selected if selected in values["appearance_backgrounds"] else ""
            )
            values["appearance_background_url"] = self.appearance_remote_url(
                saved.get("appearance_background_url")
            )
            for key in (
                "appearance_glass_opacity",
                "appearance_glass_brightness",
                "appearance_glass_blur",
                "appearance_mask_opacity",
            ):
                values[key] = self.appearance_number(saved.get(key), _appearance_defaults[key])
            return values

    def _write_appearance(self, values):
        temporary = self.appearance_path.with_name(f".{self.appearance_path.name}.tmp")
        try:
            temporary.write_text(
                json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            temporary.chmod(0o600)
            temporary.replace(self.appearance_path)
            self.appearance_path.chmod(0o600)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, payload):
        """校验并原子保存外观设置。"""
        if not isinstance(payload, dict):
            raise ValueError("appearance must be an object")
        with self._lock:
            values = self.appearance
            selected = str(
                payload.get("appearance_background", values["appearance_background"]) or ""
            )
            if selected and selected not in values["appearance_backgrounds"]:
                raise ValueError("selected background is not in the instance gallery")
            values["appearance_background"] = selected
            if "appearance_background_url" in payload:
                remote_url = str(payload.get("appearance_background_url") or "").strip()
                values["appearance_background_url"] = self.appearance_remote_url(remote_url)
                if remote_url and not values["appearance_background_url"]:
                    raise ValueError("随机图接口必须是无账号密码的 HTTP 或 HTTPS 地址")
            for key in (
                "appearance_glass_opacity",
                "appearance_glass_brightness",
                "appearance_glass_blur",
                "appearance_mask_opacity",
            ):
                if key in payload:
                    values[key] = self.appearance_number(
                        payload[key], _appearance_defaults[key]
                    )
            self._write_appearance(values)
            return values

    @staticmethod
    def image_extension(content):
        """按图片文件头魔数识别并校验支持的格式。"""
        if (
            len(content) >= 24
            and content.startswith(b"\x89PNG\r\n\x1a\n")
            and content[8:16] == b"\x00\x00\x00\rIHDR"
            and int.from_bytes(content[16:20], "big")
            and int.from_bytes(content[20:24], "big")
        ):
            return "png"
        if len(content) >= 4 and content.startswith(b"\xff\xd8\xff") and content.endswith(b"\xff\xd9"):
            return "jpg"
        if (
            len(content) >= 10
            and content.startswith((b"GIF87a", b"GIF89a"))
            and int.from_bytes(content[6:8], "little")
            and int.from_bytes(content[8:10], "little")
        ):
            return "gif"
        if (
            len(content) >= 20
            and content[:4] == b"RIFF"
            and content[8:12] == b"WEBP"
            and content[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
            and int.from_bytes(content[4:8], "little") + 8 == len(content)
        ):
            return "webp"
        if (
            len(content) >= 16
            and content[4:8] == b"ftyp"
            and 16 <= int.from_bytes(content[:4], "big") <= len(content)
            and any(
                content[index : index + 4] in {b"avif", b"avis"}
                for index in range(8, int.from_bytes(content[:4], "big"), 4)
            )
        ):
            return "avif"
        raise ValueError("background must be a PNG, JPEG, WebP, GIF or AVIF image")

    def save_background(self, content):
        """保存上传的背景图到实例图库并执行 20 张容量淘汰。"""
        if not content or len(content) > 5 * 1024 * 1024:
            raise ValueError("background image must be no larger than 5 MB")
        extension = self.image_extension(content)
        filename = f"{hashlib.sha256(content).hexdigest()}.{extension}"
        url = f"/api/appearance/background/{filename}"
        with self._lock:
            self.backgrounds_dir.mkdir(parents=True, exist_ok=True)
            target = self.backgrounds_dir / filename
            if not target.exists():
                temporary = target.with_name(f".{filename}.tmp")
                try:
                    temporary.write_bytes(content)
                    temporary.replace(target)
                    target.chmod(0o600)
                finally:
                    temporary.unlink(missing_ok=True)
            values = self.appearance
            backgrounds = [item for item in values["appearance_backgrounds"] if item != url]
            backgrounds.append(url)
            removed = backgrounds[:-20]
            values["appearance_backgrounds"] = backgrounds[-20:]
            values["appearance_background"] = url
            values["appearance_background_url"] = ""
            self._write_appearance(values)
            for item in removed:
                match = _appearance_background_re.fullmatch(item)
                if match:
                    (self.backgrounds_dir / match.group(1)).unlink(missing_ok=True)
            return values

    def delete_background(self, filename):
        """从图库移除并删除指定背景图文件。"""
        if not re.fullmatch(r"[0-9a-f]{64}\.(?:png|jpg|webp|gif|avif)", str(filename or "")):
            raise ValueError("invalid background filename")
        url = f"/api/appearance/background/{filename}"
        with self._lock:
            values = self.appearance
            if url not in values["appearance_backgrounds"]:
                raise FileNotFoundError(filename)
            values["appearance_backgrounds"] = [
                item for item in values["appearance_backgrounds"] if item != url
            ]
            if values["appearance_background"] == url:
                values["appearance_background"] = ""
            self._write_appearance(values)
            (self.backgrounds_dir / filename).unlink(missing_ok=True)
            return values

    def background_path(self, filename):
        """返回校验通过的本地背景图文件路径，不存在时返回 None。"""
        if not re.fullmatch(r"[0-9a-f]{64}\.(?:png|jpg|webp|gif|avif)", str(filename or "")):
            return None
        path = self.backgrounds_dir / filename
        return path if path.is_file() else None
