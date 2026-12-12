"""插件运行时渐进式 UDS IPC 服务端（Host 侧）与透明 Store 代理客户端（Worker 侧）。"""

from __future__ import annotations

import json
import logging
import secrets
import socketserver
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import httpx

from .store.common import enabled, localnow

logger = logging.getLogger(__name__)

MAX_IPC_BODY_BYTES = 10 * 1024 * 1024
ROUTE_PUBLIC_FIELDS = (
    "route_id",
    "route_name",
    "active",
    "enabled",
    "channel_name",
    "bind_template",
)


@dataclass(frozen=True)
class IPCIdentity:
    """绑定到单个 Worker 令牌的可信插件身份。"""

    plugin_id: str
    manifest_id: str

    @property
    def allowed_plugin_ids(self) -> set[str]:
        return {self.plugin_id, self.manifest_id}


class _IPCUnixStreamServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        logger.debug("插件 IPC 连接处理异常（客户端可能已断开）", exc_info=True)


def _normalize_entity_key(plugin_id: str, raw_key: Any) -> str:
    key = str(raw_key or "").strip()
    if not key:
        raise ValueError("entity_key is required")
    prefix = f"{plugin_id}:"
    return key if key.startswith(prefix) else f"{prefix}{key}"


def _sanitize_routes(routes: list[dict] | None) -> list[dict]:
    result = []
    for route in routes or []:
        if not isinstance(route, dict):
            continue
        item = {key: route[key] for key in ROUTE_PUBLIC_FIELDS if key in route}
        result.append(item)
    return result


def _sanitize_channels(channels: list[dict] | None) -> list[dict]:
    result = []
    for channel in channels or []:
        if not isinstance(channel, dict):
            continue
        result.append(
            {
                "name": channel.get("name"),
                "type": channel.get("type"),
                "enabled": enabled(channel.get("enabled", True)),
            }
        )
    return result


class PluginIPCHost:
    """运行在独立后台线程中的 Host 侧 UDS HTTP/JSON IPC 服务端。"""

    def __init__(self, store, socket_path: str | Path):
        self.store = store
        self.socket_path = Path(socket_path)
        self._tokens_lock = threading.Lock()
        self._tokens: dict[str, IPCIdentity] = {}
        self._lifecycle_lock = threading.Lock()
        self._server: _IPCUnixStreamServer | None = None
        self._thread: threading.Thread | None = None

    def ensure_started(self) -> Path:
        """若尚未启动则创建 Unix Socket（0o600）并在独立守护线程启动监听。"""
        with self._lifecycle_lock:
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                return self.socket_path
            self.socket_path.parent.mkdir(parents=True, exist_ok=True)
            self.socket_path.unlink(missing_ok=True)

            host = self

            class Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def address_string(self):
                    return "uds-client"

                def log_message(self, format, *args):
                    logger.debug("plugin-ipc: " + format, *args)

                def _send_json(self, status_code: int, payload: dict[str, Any]):
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)
                    self.close_connection = True

                def _read_json_body(self) -> dict[str, Any]:
                    raw_len = self.headers.get("Content-Length")
                    if not raw_len:
                        return {}
                    length = int(raw_len)
                    if length < 0 or length > MAX_IPC_BODY_BYTES:
                        raise ValueError("request body too large")
                    if length == 0:
                        return {}
                    data = self.rfile.read(length)
                    parsed = json.loads(data.decode("utf-8"))
                    if not isinstance(parsed, dict):
                        raise ValueError("request body must be a JSON object")
                    return parsed

                def _handle(self, method: str):
                    token = self.headers.get("X-Plugin-Token", "")
                    identity = host.resolve_token(token)
                    if identity is None:
                        self._send_json(401, {"detail": "unauthorized"})
                        return
                    parsed = urlparse(self.path)
                    query = parse_qs(parsed.query)
                    try:
                        body = self._read_json_body() if method in {"POST", "PUT", "PATCH"} else {}
                    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        self._send_json(400, {"detail": str(exc)})
                        return
                    status_code, payload = host._dispatch(method, parsed.path, query, body, identity)
                    self._send_json(status_code, payload)

                def do_GET(self):
                    self._handle("GET")

                def do_POST(self):
                    self._handle("POST")

                def do_PUT(self):
                    self._handle("PUT")

            server = _IPCUnixStreamServer(str(self.socket_path), Handler)
            self.socket_path.chmod(0o600)
            thread = threading.Thread(
                target=server.serve_forever,
                name="plugin-ipc-host",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()
            return self.socket_path

    def stop(self):
        """优雅关闭 IPC 服务端、清空全部令牌并清理 UDS 文件。"""
        with self._lifecycle_lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                logger.debug("关闭插件 IPC 服务端时忽略异常", exc_info=True)
            try:
                server.server_close()
            except Exception:
                logger.debug("释放插件 IPC Socket 时忽略异常", exc_info=True)
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        with self._tokens_lock:
            self._tokens.clear()
        self.socket_path.unlink(missing_ok=True)

    def issue_token(self, plugin_id: str, manifest_id: str | None = None) -> str:
        """为指定插件实例签发高熵唯一 IPC 令牌。"""
        token = secrets.token_urlsafe(32)
        identity = IPCIdentity(
            plugin_id=str(plugin_id),
            manifest_id=str(manifest_id or plugin_id),
        )
        with self._tokens_lock:
            self._tokens[token] = identity
        return token

    def revoke_token(self, token: str | None):
        """吊销指定 Worker 令牌。"""
        if not token:
            return
        with self._tokens_lock:
            self._tokens.pop(token, None)

    def resolve_token(self, token: str | None) -> IPCIdentity | None:
        """校验并返回令牌绑定的插件身份。"""
        if not token:
            return None
        with self._tokens_lock:
            return self._tokens.get(token)

    def _dispatch(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: dict[str, Any],
        identity: IPCIdentity,
    ) -> tuple[int, dict[str, Any]]:
        plugin_id = identity.plugin_id
        try:
            if method == "GET" and path == "/ipc/v1/plugin/self":
                requested = (query.get("plugin_id") or [None])[0]
                if requested is not None and requested not in identity.allowed_plugin_ids:
                    return 403, {"detail": "forbidden plugin_id"}
                candidates = []
                if requested is not None:
                    candidates.append(requested)
                for candidate in (identity.manifest_id, identity.plugin_id):
                    if candidate not in candidates:
                        candidates.append(candidate)
                data = None
                for candidate in candidates:
                    data = self.store.get_plugin_data(candidate)
                    if data is not None:
                        break
                return 200, {"data": data}

            if method == "GET" and path == "/ipc/v1/routes":
                return 200, {"routes": _sanitize_routes(self.store.routes)}

            if method == "GET" and path == "/ipc/v1/channels":
                return 200, {"channels": _sanitize_channels(self.store.channels)}

            if method == "GET" and path == "/ipc/v1/system/site-url":
                return 200, {"site_url": str(self.store.site_url or "")}

            if method == "POST" and path == "/ipc/v1/notify/route":
                outbox_id = self.store.enqueue_router(
                    body.get("route_id"),
                    body.get("title", ""),
                    body.get("content", ""),
                    push_img_url=body.get("push_img_url"),
                    push_link_url=body.get("push_link_url"),
                )
                return 200, {"outbox_id": outbox_id}

            if method == "POST" and path == "/ipc/v1/notify/channel":
                outbox_id = self.store.enqueue_channel(
                    body.get("channel_name"),
                    body.get("title", ""),
                    body.get("content", ""),
                    push_img_url=body.get("push_img_url"),
                    push_link_url=body.get("push_link_url"),
                )
                return 200, {"outbox_id": outbox_id}

            if method == "POST" and path == "/ipc/v1/monitors":
                entity_key = _normalize_entity_key(plugin_id, body.get("entity_key"))
                self.store.update_monitor(
                    plugin_id,
                    entity_key,
                    str(body.get("name") or ""),
                    str(body.get("category") or "service"),
                    str(body.get("status") or ""),
                    summary=str(body.get("summary") or ""),
                    metadata=body.get("metadata"),
                )
                return 200, {"ok": True, "provider": plugin_id, "entity_key": entity_key}

            if method == "POST" and path == "/ipc/v1/events":
                entity_key = _normalize_entity_key(plugin_id, body.get("entity_key"))
                event_id = self.store.record_event(
                    str(body.get("domain") or "plugin"),
                    plugin_id,
                    str(body.get("event_type") or ""),
                    entity_key,
                    str(body.get("severity") or "info"),
                    str(body.get("title") or ""),
                    str(body.get("summary") or ""),
                    status=str(body.get("status") or "open"),
                )
                return 200, {"event_id": event_id, "source": plugin_id, "entity_key": entity_key}

            if method == "POST" and path == "/ipc/v1/tasks/register":
                task_id = str(body.get("task_id") or "")
                if not task_id.startswith(f"{plugin_id}:"):
                    return 403, {"detail": "task_id must belong to bound plugin"}
                self.store.register_task(
                    task_id,
                    plugin_id,
                    str(body.get("name") or ""),
                    str(body.get("category") or "scheduled"),
                    str(body.get("schedule") or ""),
                    enabled_value=body.get("enabled", True),
                )
                return 200, {"ok": True, "task_id": task_id, "plugin_id": plugin_id}

            if method == "POST" and path == "/ipc/v1/tasks/prune":
                active_ids = [str(item) for item in (body.get("active_task_ids") or [])]
                if any(not item.startswith(f"{plugin_id}:") for item in active_ids):
                    return 403, {"detail": "active_task_ids must belong to bound plugin"}
                self.store.prune_plugin_tasks(plugin_id, active_ids)
                return 200, {"ok": True}

            if method == "POST" and path == "/ipc/v1/tasks/runs/start":
                task_id = str(body.get("task_id") or "")
                if not task_id.startswith(f"{plugin_id}:"):
                    return 403, {"detail": "task_id must belong to bound plugin"}
                run_id = self.store.start_task_run(task_id)
                return 200, {"run_id": run_id}

            if method == "POST" and path == "/ipc/v1/tasks/runs/finish":
                task_id = str(body.get("task_id") or "")
                if not task_id.startswith(f"{plugin_id}:"):
                    return 403, {"detail": "task_id must belong to bound plugin"}
                self.store.finish_task_run(
                    task_id,
                    body.get("run_id"),
                    float(body.get("started") or 0.0),
                    error=body.get("error"),
                )
                return 200, {"ok": True}

            if path.startswith("/ipc/v1/cache/"):
                raw_key = unquote(path[len("/ipc/v1/cache/"):])
                if not raw_key:
                    return 400, {"detail": "cache key is required"}
                namespace = f"plugin:{plugin_id}"
                scoped_key = f"{namespace}:{raw_key}"
                if method == "GET":
                    with self.store.connect() as db:
                        row = db.execute(
                            'SELECT value FROM cache WHERE namespace=? AND "key"=?',
                            (namespace, scoped_key),
                        ).fetchone()
                    if row is None:
                        return 404, {"detail": "cache key not found"}
                    raw_value = row["value"]
                    try:
                        decoded = json.loads(raw_value)
                    except (json.JSONDecodeError, TypeError):
                        decoded = raw_value
                    return 200, {"key": raw_key, "value": decoded}
                if method == "PUT":
                    if "value" not in body:
                        return 400, {"detail": "value is required"}
                    serialized = json.dumps(body["value"], ensure_ascii=False)
                    now = localnow()
                    with self.store.connect() as db:
                        db.execute(
                            """INSERT INTO cache (namespace, "key", value, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?)
                               ON CONFLICT("key") DO UPDATE SET
                                 namespace=excluded.namespace,
                                 value=excluded.value,
                                 updated_at=excluded.updated_at""",
                            (namespace, scoped_key, serialized, now, now),
                        )
                    return 200, {"key": raw_key, "saved": True}

            return 404, {"detail": "ipc endpoint not found"}
        except KeyError as exc:
            return 404, {"detail": str(exc.args[0] if exc.args else exc)}
        except ValueError as exc:
            return 400, {"detail": str(exc)}
        except Exception as exc:
            logger.exception("插件 IPC 处理失败 (%s %s plugin=%s)", method, path, plugin_id)
            return 500, {"detail": str(exc)}


class IPCStoreClient:
    """Worker 侧透明 Store 代理，通过 UDS + X-Plugin-Token 调用 Host IPC。"""

    def __init__(self, socket_path, token, plugin_id, plugin_data_dir, *, manifest_id=None, timeout=15.0):
        self.socket_path = Path(socket_path)
        self.token = str(token)
        self.plugin_id = str(plugin_id)
        self.manifest_id = str(manifest_id or plugin_id)
        self.plugin_data_dir = Path(plugin_data_dir)
        self._timeout = float(timeout)

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.HTTPTransport(uds=str(self.socket_path)),
            base_url="http://host-ipc",
            headers={"X-Plugin-Token": self.token},
            timeout=self._timeout,
        )

    def _request(self, method: str, path: str, *, params=None, json_body=None) -> httpx.Response:
        with self._new_client() as client:
            return client.request(method, path, params=params, json=json_body)

    @staticmethod
    def _raise_for_status(response: httpx.Response):
        if response.status_code < 400:
            return
        try:
            detail = response.json().get("detail") or response.text
        except Exception:
            detail = response.text
        if response.status_code == 403:
            raise PermissionError(detail)
        if response.status_code == 404:
            raise KeyError(detail)
        if response.status_code == 400:
            raise ValueError(detail)
        response.raise_for_status()

    # --- 插件配置 ---

    def get_plugin_data(self, plugin_id):
        params = {"plugin_id": str(plugin_id)} if plugin_id is not None else None
        response = self._request("GET", "/ipc/v1/plugin/self", params=params)
        self._raise_for_status(response)
        return response.json().get("data")

    def get_plugin_config(self, plugin_id):
        data = self.get_plugin_data(plugin_id)
        return dict(data.get("config") or {}) if data else {}

    # --- 脱敏路由、渠道与站点信息 ---

    @property
    def routes(self):
        response = self._request("GET", "/ipc/v1/routes")
        self._raise_for_status(response)
        return response.json().get("routes", [])

    @property
    def channels(self):
        response = self._request("GET", "/ipc/v1/channels")
        self._raise_for_status(response)
        return response.json().get("channels", [])

    @property
    def site_url(self):
        response = self._request("GET", "/ipc/v1/system/site-url")
        self._raise_for_status(response)
        return str(response.json().get("site_url") or "")

    # --- 通知投递 ---

    def enqueue_router(self, route_id, title, content, push_img_url=None, push_link_url=None):
        response = self._request(
            "POST",
            "/ipc/v1/notify/route",
            json_body={
                "route_id": route_id,
                "title": str(title),
                "content": str(content),
                "push_img_url": push_img_url,
                "push_link_url": push_link_url,
            },
        )
        self._raise_for_status(response)
        return response.json()["outbox_id"]

    def enqueue_channel(self, channel_name, title, content, push_img_url=None, push_link_url=None):
        response = self._request(
            "POST",
            "/ipc/v1/notify/channel",
            json_body={
                "channel_name": channel_name,
                "title": str(title),
                "content": str(content),
                "push_img_url": push_img_url,
                "push_link_url": push_link_url,
            },
        )
        self._raise_for_status(response)
        return response.json()["outbox_id"]

    # --- 监控、事件与任务 ---

    def update_monitor(self, provider, entity_key, name, category, status, summary="", metadata=None):
        response = self._request(
            "POST",
            "/ipc/v1/monitors",
            json_body={
                "provider": provider,
                "entity_key": entity_key,
                "name": name,
                "category": category,
                "status": status,
                "summary": summary,
                "metadata": metadata,
            },
        )
        self._raise_for_status(response)
        return response.json()

    def record_event(self, domain, source, event_type, entity_key, severity, title, summary, status="open"):
        response = self._request(
            "POST",
            "/ipc/v1/events",
            json_body={
                "domain": domain,
                "source": source,
                "event_type": event_type,
                "entity_key": entity_key,
                "severity": severity,
                "title": title,
                "summary": summary,
                "status": status,
            },
        )
        self._raise_for_status(response)
        return response.json().get("event_id")

    def register_task(self, task_id, plugin_id, name, category, schedule, enabled_value=True):
        response = self._request(
            "POST",
            "/ipc/v1/tasks/register",
            json_body={
                "task_id": task_id,
                "plugin_id": plugin_id,
                "name": name,
                "category": category,
                "schedule": schedule,
                "enabled": enabled_value,
            },
        )
        self._raise_for_status(response)
        return response.json()

    def prune_plugin_tasks(self, plugin_id, active_task_ids):
        response = self._request(
            "POST",
            "/ipc/v1/tasks/prune",
            json_body={
                "plugin_id": plugin_id,
                "active_task_ids": list(active_task_ids or []),
            },
        )
        self._raise_for_status(response)
        return response.json()

    def start_task_run(self, task_id):
        response = self._request(
            "POST",
            "/ipc/v1/tasks/runs/start",
            json_body={"task_id": task_id},
        )
        self._raise_for_status(response)
        return response.json().get("run_id")

    def finish_task_run(self, task_id, run_id, started, error=None):
        response = self._request(
            "POST",
            "/ipc/v1/tasks/runs/finish",
            json_body={
                "task_id": task_id,
                "run_id": run_id,
                "started": started,
                "error": error,
            },
        )
        self._raise_for_status(response)
        return response.json()

    # --- 命名空间隔离缓存 ---

    def cache_get(self, key):
        encoded = quote(str(key), safe="")
        response = self._request("GET", f"/ipc/v1/cache/{encoded}")
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        return response.json().get("value")

    def cache_set(self, key, value):
        encoded = quote(str(key), safe="")
        response = self._request("PUT", f"/ipc/v1/cache/{encoded}", json_body={"value": value})
        self._raise_for_status(response)
        return response.json()
