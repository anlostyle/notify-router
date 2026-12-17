"""Client for Mediary's built-in media service invitation endpoints.

These are the endpoints the Mediary web UI uses under 媒体服务 → 用户 → 创建邀请：

- ``POST   /api/media-service/invitations``      创建一次性邀请链接（返回 token，仅此一次）
- ``GET    /api/media-service/invitations``      邀请列表（不含 token）
- ``DELETE /api/media-service/invitations/:id``  删除邀请；未使用的链接立即失效
- ``GET    /api/media-service/users``            媒体用户列表（用于把已用邀请对应到注册的用户名）
- ``GET    /api/media-service/libraries``        媒体库列表（按库名限定邀请权限）
"""

import datetime
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from ..utils import config


logger = logging.getLogger(__name__)
USER_AGENT = "wx-mediary-invite/0.1.0"
UTC = datetime.timezone.utc


class MediaryError(Exception):
    pass


@dataclass
class Invitation:
    id: int
    token: str
    expires_at: str
    public_base_url: str

    @property
    def url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/invite/{self.token}"


def parse_time(value: Any) -> datetime.datetime | None:
    """Mediary 返回 ``YYYY-MM-DD HH:MM:SS``（UTC，无时区后缀）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def invitation_status(item: dict, now: datetime.datetime | None = None) -> str:
    if item.get("used_at"):
        return "used"
    if item.get("revoked_at"):
        return "revoked"
    expires = parse_time(item.get("expires_at"))
    if expires and expires <= (now or datetime.datetime.now(UTC)):
        return "expired"
    return "active"


def _error_message(response: httpx.Response, fallback: str) -> str:
    try:
        data = response.json()
    except ValueError:
        return f"{fallback}（HTTP {response.status_code}）"
    if isinstance(data, dict):
        message = data.get("error") or data.get("message") or data.get("detail")
        if message:
            return str(message)[:200]
    return f"{fallback}（HTTP {response.status_code}）"


class MediaryClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._transport = transport

    def _request(self, method: str, path: str, fallback: str, ok=(200,), **kwargs) -> httpx.Response:
        if not config.base_url:
            raise MediaryError("插件还没有配置 Mediary 地址")
        if not config.token:
            raise MediaryError("插件还没有配置 Mediary Token")
        try:
            with httpx.Client(
                base_url=config.base_url,
                headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {config.token}"},
                timeout=httpx.Timeout(30, connect=10),
                transport=self._transport,
            ) as client:
                response = client.request(method, path, **kwargs)
        except httpx.RequestError as exc:
            raise MediaryError(f"连接 Mediary 失败：{type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            raise MediaryError("Mediary Token 无效或无权限：" + _error_message(response, "鉴权失败"))
        if response.status_code not in ok:
            raise MediaryError(_error_message(response, fallback))
        return response

    def _json(self, method: str, path: str, fallback: str, ok=(200,), **kwargs) -> Any:
        response = self._request(method, path, fallback, ok=ok, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise MediaryError(f"{fallback}：返回的不是 JSON") from exc

    def create(self, hours: int, library_ids: list[str] | None = None) -> Invitation:
        body = {
            "access_mode": "selected" if library_ids else "all",
            "library_ids": list(library_ids or []),
            "expires_in_hours": hours,
        }
        data = self._json("POST", "/api/media-service/invitations", "创建邀请失败", ok=(200, 201), json=body)
        invitation = (data or {}).get("invitation") or {}
        token = str((data or {}).get("token") or "")
        if not token or not invitation.get("id"):
            raise MediaryError("Mediary 未返回邀请链接")
        return Invitation(
            id=int(invitation["id"]),
            token=token,
            expires_at=str(invitation.get("expires_at") or ""),
            public_base_url=str((data or {}).get("public_base_url") or config.base_url),
        )

    def invitations(self) -> list[dict]:
        data = self._json("GET", "/api/media-service/invitations", "获取邀请列表失败")
        return list((data or {}).get("invitations") or [])

    def delete(self, invitation_id: int) -> None:
        self._request("DELETE", f"/api/media-service/invitations/{int(invitation_id)}", "删除邀请失败", ok=(200, 204))

    def users(self) -> list[dict]:
        data = self._json("GET", "/api/media-service/users", "获取用户列表失败")
        return list((data or {}).get("users") or [])

    def libraries(self) -> list[dict]:
        data = self._json("GET", "/api/media-service/libraries", "获取媒体库失败")
        if isinstance(data, list):
            return data
        return list((data or {}).get("libraries") or [])


def client() -> MediaryClient:
    return MediaryClient()
