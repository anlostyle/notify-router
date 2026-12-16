import os

from notifyhub.controller.server import server
from notifyhub.plugin_pool_context import current_plugin_id


def _resolve_plugin_id(explicit=None):
    """插件 ID 解析：显式参数 > 共享池当前插件上下文 > 单插件 Worker 的 PLUGIN_ID 环境变量 > 占位值。"""
    return explicit or current_plugin_id.get() or os.environ.get("PLUGIN_ID") or "plugin"


def record_monitor(entity_key, name, status, summary="", category="service", metadata=None, provider=None):
    if not server._store:
        return
    plugin_id = _resolve_plugin_id(provider)
    server._store.update_monitor(plugin_id, f"{plugin_id}:{entity_key}", name, category, status, summary, metadata)


def record_event(event_type, entity_key, title, summary="", severity="info", domain="plugin", status="open", source=None):
    if not server._store:
        return
    plugin_id = _resolve_plugin_id(source)
    return server._store.record_event(domain, plugin_id, event_type, f"{plugin_id}:{entity_key}", severity, title, summary, status)
