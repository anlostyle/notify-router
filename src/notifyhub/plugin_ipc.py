"""插件运行时渐进式 UDS IPC 服务端（Host 侧）与透明 Store 代理客户端（Worker 侧）。"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import socketserver
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import httpx

from .store.common import enabled, localnow

logger = logging.getLogger(__name__)

MAX_IPC_BODY_BYTES = 10 * 1024 * 1024
# IPC 服务端有界线程池默认并发上限（可通过构造参数或环境变量覆盖）
DEFAULT_IPC_MAX_WORKERS = 24
IPC_MAX_WORKERS_ENV = "NOTIFY_PLUGIN_IPC_MAX_WORKERS"
# 单连接 socket 超时：Keep-Alive 空闲连接超时后自动释放工作线程
DEFAULT_IPC_REQUEST_TIMEOUT = 15.0
# 仅对明确幂等的方法在“空闲长连接被服务端先行断开”时重建连接重试一次；POST 严禁重试
# Worker 侧连接池：每个插件客户端最多 2 条 UDS 长连接，消除短连接线程暴涨。
# 注意 max_keepalive_connections 必须等于 max_connections：httpcore 1.0.x 判定“多余空闲连接”时
# 误按全部连接数计数，若 keepalive < max_connections，会把已分配给其他线程、尚未开始发送的连接
# 在对方阻塞 recv 期间关闭（fd 置 -1 但内核引用仍在），导致该请求挂起至 ReadTimeout。
IPC_CLIENT_LIMITS = httpx.Limits(max_connections=2, max_keepalive_connections=2, keepalive_expiry=10.0)
IDEMPOTENT_RETRY_METHODS = frozenset({"GET", "PUT"})
_RETRYABLE_TRANSPORT_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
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


def _resolve_max_workers(value: int | None) -> int:
    if value is None:
        raw = os.environ.get(IPC_MAX_WORKERS_ENV, "").strip()
        try:
            value = int(raw) if raw else DEFAULT_IPC_MAX_WORKERS
        except ValueError:
            logger.warning("环境变量 %s 非法（%r），使用默认值 %s", IPC_MAX_WORKERS_ENV, raw, DEFAULT_IPC_MAX_WORKERS)
            value = DEFAULT_IPC_MAX_WORKERS
    return max(1, min(int(value), 256))


class _IPCUnixStreamServer(socketserver.UnixStreamServer):
    """基于有界 `ThreadPoolExecutor` 的 UDS 服务端。

    - 同时处理的连接最多 `max_workers` 个，另允许 `max_pending` 个连接排队；超限连接直接关闭，
      不会无界创建线程，也不会让服务线程崩溃；
    - 在途连接数达到线程数一半时进入保守模式，Handler 在响应后主动关闭 Keep-Alive，避免空闲长连接占满线程池；
    - `server_close()` 会主动断开全部在途连接并回收线程池。
    """

    allow_reuse_address = True

    def __init__(self, server_address, handler_class, *, max_workers: int, max_pending: int | None = None):
        self.max_workers = max(1, int(max_workers))
        self.max_pending = self.max_workers * 4 if max_pending is None else max(0, int(max_pending))
        self._executor = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="plugin-ipc")
        self._slots = threading.BoundedSemaphore(self.max_workers + self.max_pending)
        self._conn_lock = threading.Lock()
        self._connections: set = set()
        self._closing = False
        super().__init__(server_address, handler_class)

    @property
    def inflight(self) -> int:
        """已接收且尚未结束（处理中 + 排队中）的连接数。"""
        with self._conn_lock:
            return len(self._connections)

    def is_saturated(self) -> bool:
        """在途连接达到线程数一半即进入保守模式：响应后关闭 Keep-Alive，为新连接预留空闲线程。"""
        return self.inflight >= max(1, self.max_workers // 2)

    def process_request(self, request, client_address):
        if self._closing or not self._slots.acquire(blocking=False):
            logger.warning("插件 IPC 连接数已达上限（%s 处理 + %s 排队），拒绝新连接", self.max_workers, self.max_pending)
            self.shutdown_request(request)
            return
        with self._conn_lock:
            self._connections.add(request)
        try:
            self._executor.submit(self._process_request_worker, request, client_address)
        except RuntimeError:
            # 线程池已关闭：释放名额并关闭连接
            self._forget(request)
            self.shutdown_request(request)

    def _forget(self, request):
        with self._conn_lock:
            if request not in self._connections:
                return
            self._connections.discard(request)
        self._slots.release()

    def _process_request_worker(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._forget(request)

    def handle_error(self, request, client_address):
        logger.debug("插件 IPC 连接处理异常（客户端可能已断开）", exc_info=True)

    def server_close(self):
        self._closing = True
        super().server_close()
        with self._conn_lock:
            pending = list(self._connections)
        for conn in pending:
            # 主动断开在途/排队连接，使阻塞在读取上的工作线程立即退出
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)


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

    def __init__(
        self,
        store,
        socket_path: str | Path,
        *,
        max_workers: int | None = None,
        max_pending: int | None = None,
        request_timeout: float = DEFAULT_IPC_REQUEST_TIMEOUT,
    ):
        self.store = store
        self.socket_path = Path(socket_path)
        self.max_workers = _resolve_max_workers(max_workers)
        self.max_pending = max_pending
        self.request_timeout = float(request_timeout)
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
                # socket 超时：Keep-Alive 空闲连接超时后自动关闭并释放线程
                timeout = host.request_timeout

                def address_string(self):
                    return "uds-client"

                def log_message(self, format, *args):
                    logger.debug("plugin-ipc: " + format, *args)

                def _send_json(self, status_code: int, payload: dict[str, Any], *, close: bool = False):
                    # 仅在客户端显式要求关闭、请求体未完整消费/异常、或服务端繁忙时关闭连接
                    if close or self.server.is_saturated():
                        self.close_connection = True
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    if self.close_connection:
                        self.send_header("Connection", "close")
                    else:
                        self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(raw)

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
                    try:
                        self._handle_inner(method)
                    except (BrokenPipeError, ConnectionResetError):
                        self.close_connection = True
                    except Exception:
                        logger.exception("插件 IPC 请求处理异常 (%s %s)", method, self.path)
                        self.close_connection = True
                        try:
                            self._send_json(500, {"detail": "internal ipc error"}, close=True)
                        except OSError:
                            pass

                def _handle_inner(self, method: str):
                    token = self.headers.get("X-Plugin-Token", "")
                    identity = host.resolve_token(token)
                    if identity is None:
                        # 未读取请求体，必须关闭连接以免残留字节污染下一请求
                        self._send_json(401, {"detail": "unauthorized"}, close=True)
                        return
                    parsed = urlparse(self.path)
                    query = parse_qs(parsed.query)
                    if method in {"POST", "PUT", "PATCH"}:
                        try:
                            body = self._read_json_body()
                        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                            self._send_json(400, {"detail": str(exc)}, close=True)
                            return
                    else:
                        body = {}
                        if (self.headers.get("Content-Length") or "0").strip() not in {"", "0"}:
                            # 非预期携带请求体的 GET：不消费请求体，响应后关闭连接
                            self.close_connection = True
                    status_code, payload = host._dispatch(method, parsed.path, query, body, identity)
                    self._send_json(status_code, payload)

                def do_GET(self):
                    self._handle("GET")

                def do_POST(self):
                    self._handle("POST")

                def do_PUT(self):
                    self._handle("PUT")

            server = _IPCUnixStreamServer(
                str(self.socket_path),
                Handler,
                max_workers=self.max_workers,
                max_pending=self.max_pending,
            )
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
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _new_client(self) -> httpx.Client:
        # 注意：传入自定义 transport 时 httpx 会忽略 Client(limits=...)，连接池限制必须设置在 transport 上
        return httpx.Client(
            transport=httpx.HTTPTransport(uds=str(self.socket_path), limits=IPC_CLIENT_LIMITS),
            base_url="http://host-ipc",
            headers={"X-Plugin-Token": self.token},
            timeout=self._timeout,
        )

    def _shared_client(self) -> httpx.Client:
        """线程安全地获取可复用的长连接客户端（按需惰性创建）。"""
        with self._client_lock:
            if self._client is None:
                self._client = self._new_client()
            return self._client

    def close(self):
        """关闭复用的长连接客户端；之后如再发起调用会按需重新建立连接。"""
        with self._client_lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()

    def _request(self, method: str, path: str, *, params=None, json_body=None) -> httpx.Response:
        method = method.upper()
        try:
            return self._shared_client().request(method, path, params=params, json=json_body)
        except _RETRYABLE_TRANSPORT_ERRORS as exc:
            # POST 等非幂等请求严禁自动重试，避免通知重复投递
            if method not in IDEMPOTENT_RETRY_METHODS:
                raise
            logger.debug("插件 IPC 长连接已被断开（%s），重建连接后重试一次 %s %s", type(exc).__name__, method, path)
        # 使用全新连接重试一次，避免再次取到连接池中的失效连接
        with self._new_client() as retry_client:
            return retry_client.request(method, path, params=params, json=json_body)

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
