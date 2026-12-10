import binascii
import fnmatch
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from base64 import b64decode, urlsafe_b64decode, urlsafe_b64encode
from collections import deque
from collections.abc import Callable

from fastapi import Cookie, Depends, Header, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

security = HTTPBasic(auto_error=False)
SESSION_COOKIE = "notify_session"
DEFAULT_ADMIN_USER = "admin"
DEFAULT_ADMIN_PASSWORD = "password"
PASSWORD_HASH_ITERATIONS = 310_000
# 企业微信回调自行校验签名；其余插件路径默认需控制台登录，除非 manifest.public_paths 显式放行。
DEFAULT_PUBLIC_PLUGIN_PATHS = ("chat",)


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


def api_auth(authorization: str | None = Header(default=None)):
    """校验通知入站接口的 Bearer Token（未配置 NOTIFY_API_TOKEN 时放行）。"""
    token = os.environ.get("NOTIFY_API_TOKEN", "")
    if token and not hmac.compare_digest(authorization or "", f"Bearer {token}"):
        raise HTTPException(401, "invalid API token")


def hash_password(password: str) -> str:
    """使用 PBKDF2-SHA256 对管理员密码生成带盐哈希。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_HASH_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_HASH_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    """校验明文密码与持久化的 PBKDF2-SHA256 哈希是否匹配。"""
    try:
        algorithm, iterations, salt_hex, digest_hex = str(encoded).split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations)
        if not 10_000 <= iterations <= 1_000_000:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual, expected)
    except (TypeError, ValueError):
        return False


class AuthService:
    """管理单个应用实例的管理员认证、会话签名、登录限流与插件访问控制。"""

    def __init__(self, store_getter: Callable[[], object]):
        self._store_getter = store_getter
        self.login_failures = deque(maxlen=1000)
        self.login_lock = threading.Lock()
        self.security_lock = threading.RLock()
        self.admin_auth = self._build_admin_auth()

    def _build_admin_auth(self):
        def admin_auth(
            credentials: HTTPBasicCredentials | None = Depends(security),
            notify_session: str | None = Cookie(default=None),
        ):
            if self.valid_session(notify_session):
                return
            if credentials and self.valid_admin(credentials.username, credentials.password):
                return
            raise HTTPException(401, "authentication required")

        return admin_auth

    def security_path(self):
        return self._store_getter().conf_dir / "security.json"

    def read_security(self) -> dict:
        path = self.security_path()
        with self.security_lock:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                return {}
            return value if isinstance(value, dict) else {}

    def save_security(self, value: dict):
        path = self.security_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        with self.security_lock:
            try:
                temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                temporary.chmod(0o600)
                os.replace(temporary, path)
                path.chmod(0o600)
            finally:
                temporary.unlink(missing_ok=True)

    def admin_user(self) -> str:
        return os.environ.get("NH_USER") or DEFAULT_ADMIN_USER

    def admin_password(self) -> str:
        return os.environ.get("NH_PASSWORD") or DEFAULT_ADMIN_PASSWORD

    def password_change_required(self) -> bool:
        security_data = self.read_security()
        if security_data.get("password_hash"):
            return False
        return self.admin_password() in {DEFAULT_ADMIN_PASSWORD, "change-me"}

    def session_version(self) -> int:
        try:
            return max(0, int(self.read_security().get("session_version", 0)))
        except (TypeError, ValueError):
            return 0

    def session_signing_key(self) -> str:
        configured = os.environ.get("SESSION_SECRET", "").strip()
        if configured:
            return configured
        persisted = str(self.read_security().get("session_secret") or "").strip()
        return persisted or self.admin_password()

    def persist_admin_password(self, password: str):
        security_data = self.read_security()
        security_data["password_hash"] = hash_password(password)
        security_data["password_changed_at"] = int(time.time())
        security_data["session_version"] = self.session_version() + 1
        if not os.environ.get("SESSION_SECRET") and not security_data.get("session_secret"):
            security_data["session_secret"] = secrets.token_hex(32)
        self.save_security(security_data)

    def valid_admin(self, username: str | None, password: str | None) -> bool:
        if not hmac.compare_digest(username or "", self.admin_user()):
            return False
        persisted_hash = self.read_security().get("password_hash")
        if persisted_hash:
            return verify_password(password or "", persisted_hash)
        return hmac.compare_digest(password or "", self.admin_password())

    def login_blocked(self, client: str) -> bool:
        now = time.monotonic()
        with self.login_lock:
            recent = [(host, stamp) for host, stamp in self.login_failures if stamp > now - 300]
            self.login_failures.clear()
            self.login_failures.extend(recent)
            return sum(host == client for host, _ in recent) >= 10

    def login_failed(self, client: str):
        with self.login_lock:
            self.login_failures.append((client, time.monotonic()))

    def login_succeeded(self, client: str):
        with self.login_lock:
            recent = [(host, stamp) for host, stamp in self.login_failures if host != client]
            self.login_failures.clear()
            self.login_failures.extend(recent)

    def session_token(self, username: str, expires: int | None = None) -> str:
        expires = expires or int(time.time()) + 86400 * 30
        payload = urlsafe_b64encode(f"{username}:{expires}:{self.session_version()}".encode()).decode().rstrip("=")
        key = self.session_signing_key()
        signature = hmac.new(key.encode(), payload.encode(), "sha256").hexdigest()
        return f"{payload}.{signature}"

    def valid_session(self, token: str | None) -> bool:
        try:
            payload, signature = token.split(".", 1)
            key = self.session_signing_key()
            expected = hmac.new(key.encode(), payload.encode(), "sha256").hexdigest()
            if not key or not hmac.compare_digest(signature, expected):
                return False
            raw = urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
            parts = raw.rsplit(":", 2)
            if len(parts) == 3:
                username, expires, version = parts
                if int(version) != self.session_version():
                    return False
            else:
                username, expires = raw.rsplit(":", 1)
                if self.session_version() != 0:
                    return False
            return username == self.admin_user() and int(expires) > time.time()
        except (AttributeError, ValueError, TypeError, OverflowError):
            return False

    def request_is_admin(self, request: Request) -> bool:
        if self.valid_session(request.cookies.get(SESSION_COOKIE)):
            return True
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic" or not value:
            return False
        try:
            username, _, password = b64decode(value.strip(), validate=True).decode().partition(":")
        except (ValueError, UnicodeDecodeError, binascii.Error):
            return False
        return self.valid_admin(username, password)

    @staticmethod
    def plugin_path_public(plugin_supervisor, plugin_id: str, path: str) -> bool:
        manifest = plugin_supervisor.manifest_for(plugin_id) or {}
        patterns = manifest.get("public_paths")
        if not isinstance(patterns, list):
            patterns = DEFAULT_PUBLIC_PLUGIN_PATHS
        normalized = path.strip("/")
        return any(fnmatch.fnmatchcase(normalized, str(pattern).strip("/")) for pattern in patterns)
