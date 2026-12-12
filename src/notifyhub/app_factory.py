import asyncio
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import AuthService, DEFAULT_ADMIN_PASSWORD
from .builtin_plugins import register_builtin_plugins
from .controller.schedule import start_scheduler, stop_scheduler
from .controller.server import Server
from .modules.monitor.api import build_monitor_router
from .modules.tasks.api import build_task_router
from .plugin_store import PluginStore
from .plugin_supervisor import PluginSupervisor
from .plugins.common import run_after_setup_hooks
from .routers import (
    build_admin_router,
    build_appearance_router,
    build_auth_router,
    build_ingest_router,
    build_plugin_proxy_router,
    build_plugins_admin_router,
    build_system_router,
)
from .routers.system import STATIC_DIR
from .store import Store, enabled, redact_secret_text
from .worker import DeliveryWorker

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("notifyhub")
LOG_BUFFER = deque(maxlen=500)


class MemoryLogHandler(logging.Handler):
    """将根日志写入脱敏内存环形缓冲区的处理器。"""

    def emit(self, record):
        LOG_BUFFER.append(
            {
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "logger": record.name,
                "message": redact_secret_text(self.format(record)),
            }
        )


if not any(isinstance(handler, MemoryLogHandler) for handler in logging.getLogger().handlers):
    logging.getLogger().addHandler(MemoryLogHandler())


class AppContext:
    """持有单个 Notify Router 应用实例的仓储、后台线程、插件运行时与认证状态。"""

    def __init__(
        self,
        *,
        store: Store,
        worker: DeliveryWorker,
        plugin_store: PluginStore,
        plugin_supervisor: PluginSupervisor,
        log_buffer: deque,
        auth: AuthService | None = None,
        builtin_plugin_manifests: list | None = None,
        module_ref: Any = None,
    ):
        self._store = store
        self._worker = worker
        self._plugin_store = plugin_store
        self._plugin_supervisor = plugin_supervisor
        self._log_buffer = log_buffer
        self._builtin_plugin_manifests = list(builtin_plugin_manifests or [])
        self._module_ref = module_ref
        self.auth = auth or AuthService(lambda: self.store)

    def _resolve(self, attr: str, fallback: Any):
        if self._module_ref is not None:
            return getattr(self._module_ref, attr, fallback)
        return fallback

    @property
    def store(self) -> Store:
        return self._resolve("store", self._store)

    @property
    def worker(self) -> DeliveryWorker:
        return self._resolve("worker", self._worker)

    @property
    def plugin_store(self) -> PluginStore:
        return self._resolve("plugin_store", self._plugin_store)

    @property
    def plugin_supervisor(self) -> PluginSupervisor:
        return self._resolve("plugin_supervisor", self._plugin_supervisor)

    @property
    def builtin_plugin_manifests(self) -> list:
        return self._resolve("builtin_plugin_manifests", self._builtin_plugin_manifests)

    @property
    def log_buffer(self) -> deque:
        return self._resolve("LOG_BUFFER", self._log_buffer)

    def all_plugin_manifests(self) -> list:
        return self.builtin_plugin_manifests + self.plugin_supervisor.manifests


class _StoreProxy:
    """将外部模块（内置插件、监控、任务中心）持有的 store 引用动态转发至当前 AppContext.store。"""

    def __init__(self, ctx: AppContext):
        self._ctx = ctx

    def __getattr__(self, name: str):
        return getattr(self._ctx.store, name)


def _build_lifespan(ctx: AppContext):
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not os.environ.get("NH_PASSWORD") or os.environ.get("NH_PASSWORD") in {DEFAULT_ADMIN_PASSWORD, "change-me"}:
            logger.warning("NH_PASSWORD is missing or still uses the default value; change it in the management console")
        if not os.environ.get("SESSION_SECRET"):
            logger.warning("SESSION_SECRET is unset; session signing falls back to NH_PASSWORD")
        ctx.worker.start()
        plugin_tasks = enabled(os.environ.get("PLUGIN_TASKS_ENABLED", "1"))
        if plugin_tasks:
            start_scheduler()
            await run_after_setup_hooks(logger)
        else:
            logger.info("plugin background tasks disabled")
        await asyncio.to_thread(ctx.plugin_supervisor.start_all)
        yield
        await asyncio.to_thread(ctx.plugin_supervisor.stop_all)
        if plugin_tasks:
            stop_scheduler()
        ctx.worker.stop()

    return lifespan


class NoCacheStaticFiles(StaticFiles):
    """为静态资源附加 Cache-Control: no-cache，保留原生 ETag/304 协商缓存。"""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(
    data_dir: str | Path | None = None,
    *,
    store: Store | None = None,
    worker: DeliveryWorker | None = None,
    plugin_store: PluginStore | None = None,
    plugin_supervisor: PluginSupervisor | None = None,
    log_buffer: deque | None = None,
    module_ref: Any = None,
    register_builtin: bool = True,
) -> FastAPI:
    """创建并装配相互隔离的 Notify Router FastAPI 应用实例。"""
    resolved_dir = store.data_dir if store is not None else Path(data_dir if data_dir is not None else os.environ.get("WORKDIR", "/data"))
    resolved_store = store or Store(resolved_dir)
    Server.configure(resolved_store)
    resolved_worker = worker or DeliveryWorker(resolved_store)
    resolved_store.on_enqueue = resolved_worker.wake
    resolved_plugin_store = plugin_store or PluginStore(resolved_store)
    resolved_plugin_supervisor = plugin_supervisor or PluginSupervisor(resolved_store)
    resolved_log_buffer = LOG_BUFFER if log_buffer is None else log_buffer

    ctx = AppContext(
        store=resolved_store,
        worker=resolved_worker,
        plugin_store=resolved_plugin_store,
        plugin_supervisor=resolved_plugin_supervisor,
        log_buffer=resolved_log_buffer,
        module_ref=module_ref,
    )

    app = FastAPI(title="Notify Router", version=__version__, lifespan=_build_lifespan(ctx))
    app.state.ctx = ctx
    app.state.auth = ctx.auth

    store_proxy = _StoreProxy(ctx)

    app.include_router(build_system_router(ctx))
    app.include_router(build_appearance_router(ctx))
    app.include_router(build_auth_router(ctx))
    app.include_router(build_ingest_router(ctx))
    app.include_router(build_admin_router(ctx))
    app.include_router(build_plugins_admin_router(ctx))

    # 内置插件路由必须在通配插件代理路由之前注册，避免被 /api/plugins/{plugin_id}/{path:path} 截胡。
    if register_builtin:
        ctx._builtin_plugin_manifests = register_builtin_plugins(app, store_proxy)
    app.include_router(build_monitor_router(store_proxy, ctx.auth.admin_auth))
    app.include_router(build_task_router(store_proxy, ctx.auth.admin_auth))
    app.include_router(build_plugin_proxy_router(ctx))

    app.mount("/static", NoCacheStaticFiles(directory=STATIC_DIR), name="static")
    return app
