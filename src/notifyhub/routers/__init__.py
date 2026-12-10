from .admin import build_admin_router
from .appearance import build_appearance_router
from .auth import build_auth_router
from .ingest import build_ingest_router
from .plugins import build_plugin_proxy_router, build_plugins_admin_router
from .system import build_system_router

__all__ = [
    "build_admin_router",
    "build_appearance_router",
    "build_auth_router",
    "build_ingest_router",
    "build_plugin_proxy_router",
    "build_plugins_admin_router",
    "build_system_router",
]
