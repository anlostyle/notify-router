"""插件共享 Worker 池的上下文绑定、多插件 IPC 路由与日志前缀标记。

共享池中多个插件运行在同一个 Worker 子进程内，每个插件仍持有 Host 签发的独立 IPC 令牌。
本模块负责在每次 Store 调用时识别「当前是哪个插件在调用」，并只使用该插件自己的令牌；
无法识别来源时一律拒绝，绝不回退到任何默认插件的令牌。
"""

from __future__ import annotations

import inspect
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

logger = logging.getLogger("notifyhub.plugin-pool")

PLUGIN_PACKAGE_PREFIX = "_notifyhub_plugin_"
# 调用栈兜底识别时最多向上检查的帧数
STACK_SCAN_DEPTH = 24
# 旧版 SDK 在缺少 PLUGIN_ID 环境变量时使用的占位来源名
_LEGACY_PLACEHOLDER_SOURCE = "plugin"

current_plugin_id: ContextVar[str | None] = ContextVar("notifyhub_current_plugin_id", default=None)


def plugin_package_name(plugin_id: str) -> str:
    """返回插件被导入时使用的顶层包名（与 PluginLoader 保持一致）。"""
    return PLUGIN_PACKAGE_PREFIX + re.sub(r"\W+", "_", str(plugin_id))


@contextmanager
def bind_plugin_context(plugin_id: str | None) -> Iterator[str | None]:
    """在当前上下文中绑定插件 ID；支持嵌套，退出时精确恢复上一层绑定。"""
    token = current_plugin_id.set(plugin_id)
    try:
        yield plugin_id
    finally:
        current_plugin_id.reset(token)


def _match_package(module_name: str, package_to_id: dict[str, str]) -> str | None:
    """按包名边界匹配（避免 `_notifyhub_plugin_a` 误匹配 `_notifyhub_plugin_a_b`）。"""
    if not module_name or not module_name.startswith(PLUGIN_PACKAGE_PREFIX):
        return None
    head = module_name.split(".", 1)[0]
    return package_to_id.get(head)


def resolve_plugin_from_stack(package_to_id: dict[str, str], *, depth: int = STACK_SCAN_DEPTH) -> str | None:
    """沿调用栈向上查找首个属于已注册插件包的帧，返回其插件 ID。"""
    frame = inspect.currentframe()
    try:
        current = frame.f_back if frame is not None else None
        checked = 0
        while current is not None and checked < depth:
            plugin_id = _match_package(current.f_globals.get("__name__", "") or "", package_to_id)
            if plugin_id:
                return plugin_id
            current = current.f_back
            checked += 1
        return None
    finally:
        # 显式断开帧引用，避免引用环拖慢回收
        del frame


class PoolIPCRouter:
    """共享池 Worker 侧 Store 代理：按调用来源插件选择对应的 IPCStoreClient。"""

    def __init__(
        self,
        clients: dict[str, Any],
        alias_to_id: dict[str, str] | None = None,
        package_to_id: dict[str, str] | None = None,
    ):
        self._clients = dict(clients)
        aliases = {pid: pid for pid in self._clients}
        for alias, canonical in (alias_to_id or {}).items():
            if canonical in self._clients:
                aliases.setdefault(str(alias), canonical)
        self._alias_to_id = aliases
        # 允许调用方传入共享字典，以便后续加载的插件包也能被识别
        self._package_to_id = package_to_id if package_to_id is not None else {}
        for pid in self._clients:
            self._package_to_id.setdefault(plugin_package_name(pid), pid)

    # --- 上下文解析 ---

    @property
    def plugin_ids(self) -> list[str]:
        return list(self._clients)

    def canonical_id(self, plugin_id: str | None) -> str | None:
        if plugin_id is None:
            return None
        return self._alias_to_id.get(str(plugin_id))

    def _try_resolve_current(self) -> str | None:
        bound = current_plugin_id.get()
        if bound is not None:
            canonical = self.canonical_id(bound)
            if canonical is None:
                # 已绑定的上下文不属于本池：视为无法识别，交由调用方拒绝
                logger.warning("当前绑定的插件上下文 %s 不属于本共享池", bound)
            return canonical
        return resolve_plugin_from_stack(self._package_to_id)

    def resolve_current_plugin_id(self) -> str:
        """解析当前调用来源插件；无法识别时抛出 RuntimeError，绝不回退。"""
        plugin_id = self._try_resolve_current()
        if plugin_id is None:
            raise RuntimeError("无法识别当前插件上下文，拒绝跨插件 IPC 调用")
        return plugin_id

    def _client_for_current(self):
        return self._clients[self.resolve_current_plugin_id()]

    def _client_for_explicit(self, plugin_id: str | None):
        """显式 plugin_id 优先；若同时能识别调用来源且两者不一致则拒绝（禁止跨插件读取）。"""
        if plugin_id is None:
            return self._client_for_current()
        canonical = self.canonical_id(plugin_id)
        if canonical is None:
            raise PermissionError("forbidden plugin_id")
        caller = self._try_resolve_current()
        if caller is not None and caller != canonical:
            raise PermissionError("forbidden plugin_id")
        return self._clients[canonical]

    def _client_for_task(self, task_id: str):
        prefix = str(task_id or "").split(":", 1)[0] if ":" in str(task_id or "") else None
        canonical = self.canonical_id(prefix) if prefix else None
        if canonical is not None:
            caller = self._try_resolve_current()
            if caller is not None and caller != canonical:
                raise PermissionError("task_id must belong to bound plugin")
            return self._clients[canonical]
        return self._client_for_current()

    @staticmethod
    def _repair_legacy_key(entity_key, source, plugin_id: str):
        """旧版 SDK 在共享池中拿不到 PLUGIN_ID，会生成 `plugin:<key>`；此处修正为真实插件前缀。"""
        key = str(entity_key or "")
        placeholder = f"{_LEGACY_PLACEHOLDER_SOURCE}:"
        if source in (None, "", _LEGACY_PLACEHOLDER_SOURCE) and key.startswith(placeholder):
            return f"{plugin_id}:{key[len(placeholder):]}", plugin_id
        return entity_key, (plugin_id if source in (None, "", _LEGACY_PLACEHOLDER_SOURCE) else source)

    # --- 插件配置 ---

    def get_plugin_data(self, plugin_id):
        return self._client_for_explicit(plugin_id).get_plugin_data(plugin_id)

    def get_plugin_config(self, plugin_id):
        return self._client_for_explicit(plugin_id).get_plugin_config(plugin_id)

    # --- 脱敏路由、渠道与站点信息 ---

    @property
    def routes(self):
        return self._client_for_current().routes

    @property
    def channels(self):
        return self._client_for_current().channels

    @property
    def site_url(self):
        return self._client_for_current().site_url

    # --- 通知投递 ---

    def enqueue_router(self, route_id, title, content, push_img_url=None, push_link_url=None):
        return self._client_for_current().enqueue_router(route_id, title, content, push_img_url, push_link_url)

    def enqueue_channel(self, channel_name, title, content, push_img_url=None, push_link_url=None):
        return self._client_for_current().enqueue_channel(channel_name, title, content, push_img_url, push_link_url)

    # --- 监控、事件与任务 ---

    def update_monitor(self, provider, entity_key, name, category, status, summary="", metadata=None):
        plugin_id = self.resolve_current_plugin_id()
        entity_key, provider = self._repair_legacy_key(entity_key, provider, plugin_id)
        return self._clients[plugin_id].update_monitor(provider, entity_key, name, category, status, summary, metadata)

    # 任务说明中的别名，与 update_monitor 等价
    upsert_monitor = update_monitor

    def record_event(self, domain, source, event_type, entity_key, severity, title, summary, status="open"):
        plugin_id = self.resolve_current_plugin_id()
        entity_key, source = self._repair_legacy_key(entity_key, source, plugin_id)
        return self._clients[plugin_id].record_event(
            domain, source, event_type, entity_key, severity, title, summary, status=status
        )

    def register_task(self, task_id, plugin_id, name, category, schedule, enabled_value=True):
        if plugin_id is not None and self.canonical_id(plugin_id) is not None:
            client = self._client_for_explicit(plugin_id)
        else:
            client = self._client_for_task(task_id)
        return client.register_task(task_id, client.plugin_id, name, category, schedule, enabled_value=enabled_value)

    def prune_plugin_tasks(self, plugin_id, active_task_ids):
        client = self._client_for_explicit(plugin_id)
        return client.prune_plugin_tasks(client.plugin_id, active_task_ids)

    def start_task_run(self, task_id):
        return self._client_for_task(task_id).start_task_run(task_id)

    def finish_task_run(self, task_id, run_id, started, error=None):
        return self._client_for_task(task_id).finish_task_run(task_id, run_id, started, error=error)

    # --- 命名空间隔离缓存 ---

    def cache_get(self, key):
        return self._client_for_current().cache_get(key)

    def cache_set(self, key, value):
        return self._client_for_current().cache_set(key, value)

    get_cache = cache_get
    set_cache = cache_set

    # --- 生命周期 ---

    def close(self):
        for plugin_id, client in self._clients.items():
            try:
                client.close()
            except Exception:
                logger.debug("关闭插件 %s 的 IPC 客户端时忽略异常", plugin_id, exc_info=True)

    def __getattr__(self, name):
        # 其余只读属性（如 plugin_data_dir、manifest_id）按当前插件上下文委派
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            client = self._client_for_current()
        except RuntimeError as exc:
            # 转为 AttributeError，避免 hasattr() 等探测在无上下文时抛出非预期异常
            raise AttributeError(f"{name}（{exc}）") from exc
        return getattr(client, name)


class PluginLogPrefixFilter(logging.Filter):
    """为共享 Worker 中可归属插件的日志加稳定前缀 `[plugin:<id>] `，供 Supervisor 分流。"""

    def __init__(self, package_to_id: dict[str, str] | None = None, alias_to_id: dict[str, str] | None = None):
        super().__init__()
        self.package_to_id = package_to_id if package_to_id is not None else {}
        self.alias_to_id = alias_to_id if alias_to_id is not None else {}

    def _resolve(self, record: logging.LogRecord) -> str | None:
        by_name = _match_package(record.name or "", self.package_to_id)
        if by_name:
            return by_name
        bound = current_plugin_id.get()
        if bound is None:
            return None
        return self.alias_to_id.get(bound, bound)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            plugin_id = self._resolve(record)
        except Exception:
            return True
        if not plugin_id:
            return True
        prefix = f"[plugin:{plugin_id}] "
        message = record.msg if isinstance(record.msg, str) else str(record.msg)
        if not message.startswith(prefix):
            # 前缀中的 % 需转义，避免干扰 %-格式化参数
            escaped = prefix.replace("%", "%%") if record.args else prefix
            if not message.startswith(escaped):
                record.msg = escaped + message
        return True
