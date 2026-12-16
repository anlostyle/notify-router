"""Notify Router 分域持久化包对外公开入口。

`Store` 通过模块级 `__getattr__`（PEP 562）延迟导入：仅导入 `notifyhub.store.common`
的轻量调用方（如 IPC 模式下的插件 Worker）不会连带加载 `facade` / `migrations` 等模块。
`from notifyhub.store import Store` 的既有用法保持不变。
"""

from typing import TYPE_CHECKING

from .common import default_templates, enabled, localnow, redact_secret_text

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from .facade import Store

__all__ = [
    "Store",
    "default_templates",
    "enabled",
    "localnow",
    "redact_secret_text",
]


def __getattr__(name):
    if name == "Store":
        from .facade import Store

        return Store
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
