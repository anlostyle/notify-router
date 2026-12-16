import argparse
import json
import logging
import os
import asyncio
import shutil
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, WebSocketException, status
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketClose

from .controller.schedule import (
    pause_plugin_jobs,
    pause_scheduler,
    registered_task_ids,
    resume_plugin_jobs,
    resume_scheduler,
    start_scheduler,
    stop_scheduler,
)
from .controller.server import Server
from .plugin_ipc import IPCStoreClient
from .plugin_loader import PluginLoader
from .plugin_pool_context import (
    PluginLogPrefixFilter,
    PoolIPCRouter,
    bind_plugin_context,
    current_plugin_id,
    plugin_package_name,
)
from .plugins.common import run_after_setup_hooks
# 仅导入轻量公共工具；Store 只在非 IPC 兼容分支按需延迟导入，避免 IPC Worker 加载持久化层
from .store.common import enabled


logger = logging.getLogger("notifyhub.plugin-worker")


if not logging.getLogger().handlers:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _migrate_legacy_conf(data_dir: Path, sandbox_dir: Path, plugin_id: str, manifest_id: str):
    """将旧版 WORKDIR/conf/<id> 幂等复制到插件沙箱 conf/ 目录，不覆盖已有文件。"""
    seen = []
    for key in (plugin_id, manifest_id):
        if key and key not in seen:
            seen.append(key)
    for key in seen:
        legacy_conf = data_dir / "conf" / key
        sandbox_conf = sandbox_dir / "conf" / key
        if sandbox_conf.exists():
            continue
        if legacy_conf.is_dir():
            sandbox_conf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(legacy_conf, sandbox_conf)
        elif legacy_conf.is_file():
            sandbox_conf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy_conf, sandbox_conf)


def create_worker(
    plugin_dir,
    data_dir=None,
    *,
    ipc_socket=None,
    ipc_token=None,
    plugin_data_dir=None,
    runtime_dir=None,
    sandbox_dir=None,
):
    plugin_dir = Path(plugin_dir)
    plugin_id = plugin_dir.name
    manifest_data = json.loads((plugin_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_id = str(manifest_data.get("id") or plugin_id)

    resolved_ipc_socket = ipc_socket or os.environ.get("NOTIFY_PLUGIN_IPC_SOCKET")
    resolved_ipc_token = ipc_token or os.environ.get("NOTIFY_PLUGIN_IPC_TOKEN")
    use_ipc = bool(resolved_ipc_socket and resolved_ipc_token)

    if use_ipc:
        base_fallback = Path(data_dir) if data_dir is not None else None
        if plugin_data_dir is not None:
            plugin_data = Path(plugin_data_dir)
        elif os.environ.get("PLUGIN_DATA_DIR"):
            plugin_data = Path(os.environ["PLUGIN_DATA_DIR"])
        elif base_fallback is not None:
            plugin_data = base_fallback / "plugin-data" / plugin_id
        else:
            raise ValueError("plugin_data_dir is required in IPC mode")
        plugin_data.mkdir(parents=True, exist_ok=True)
        sandbox = Path(sandbox_dir or os.environ.get("WORKDIR") or plugin_data)
        sandbox.mkdir(parents=True, exist_ok=True)
        runtime = Path(runtime_dir) if runtime_dir is not None else (plugin_data / "python")
        store = IPCStoreClient(
            resolved_ipc_socket,
            resolved_ipc_token,
            plugin_id,
            plugin_data,
            manifest_id=manifest_id,
        )
    else:
        resolved_data_dir = Path(data_dir if data_dir is not None else os.environ.get("WORKDIR", "/data"))
        plugin_data = Path(plugin_data_dir) if plugin_data_dir is not None else (resolved_data_dir / "plugin-data" / plugin_id)
        plugin_data.mkdir(parents=True, exist_ok=True)
        sandbox = Path(sandbox_dir) if sandbox_dir is not None else (resolved_data_dir / "plugin-sandbox" / plugin_id)
        sandbox.mkdir(parents=True, exist_ok=True)
        sandbox.chmod(0o700)
        _migrate_legacy_conf(resolved_data_dir, sandbox, plugin_id, manifest_id)
        runtime = Path(runtime_dir) if runtime_dir is not None else (resolved_data_dir / "plugin-runtime" / plugin_id / "python")
        from .store import Store

        store = Store(resolved_data_dir)

    legacy_state_paths = {"state.json", "plugin_state.json"}
    for relative in legacy_state_paths | set(manifest_data.get("preserve") or []):
        source = plugin_dir / relative
        destination = plugin_data / relative
        if source.is_file() and not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)

    os.environ["WORKDIR"] = str(sandbox)
    os.environ["PLUGIN_ID"] = plugin_id
    os.environ["PLUGIN_DATA_DIR"] = str(plugin_data)
    Server.configure(store)

    loader = PluginLoader(None, store)
    app = FastAPI(title=f"Plugin Worker: {plugin_id}")
    loader.app = app
    manifest = loader.load_one(plugin_dir, runtime)
    if not manifest:
        raise RuntimeError(f"plugin is disabled: {plugin_id}")

    state = {"active": False, "setup_done": False}

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            stop_scheduler()
            close = getattr(store, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.debug("关闭插件 Store 客户端时忽略异常", exc_info=True)

    app.router.lifespan_context = lifespan

    @app.get("/__health")
    def health():
        return {
            "status": "ok",
            "id": manifest["id"],
            "version": str(manifest.get("version") or ""),
            "active": state["active"],
        }

    async def _activate_impl():
        if not state["active"] and enabled(os.environ.get("PLUGIN_TASKS_ENABLED", "1")):
            if not state["setup_done"]:
                start_scheduler()
                await run_after_setup_hooks(logger)
                store.prune_plugin_tasks(plugin_id, registered_task_ids())
                state["setup_done"] = True
            else:
                resume_scheduler()
        state["active"] = True
        return {"status": "ok", "active": True}

    @app.post("/__activate")
    async def activate():
        return await _activate_impl()

    @app.post("/__reactivate")
    async def reactivate():
        return await _activate_impl()

    @app.post("/__deactivate")
    def deactivate():
        if state["active"]:
            pause_scheduler()
        state["active"] = False
        return {"status": "ok", "active": False}

    return app


POOL_TOKENS_ENV = "NOTIFY_PLUGIN_POOL_TOKENS_JSON"
# 共享池 Worker 进程内绝不允许出现的主控敏感环境变量
POOL_PRIVATE_ENV = ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN", "NOTIFY_PLUGIN_IPC_TOKEN")


def _pop_pool_tokens_from_env() -> dict[str, str]:
    """读取共享池各插件 IPC 令牌后立即从进程环境删除，避免泄漏给插件代码或子进程。"""
    raw = os.environ.pop(POOL_TOKENS_ENV, None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("环境变量 %s 不是合法 JSON，已忽略", POOL_TOKENS_ENV)
        return {}
    if not isinstance(data, dict):
        logger.error("环境变量 %s 必须是 {plugin_id: token} 对象，已忽略", POOL_TOKENS_ENV)
        return {}
    return {str(key): str(value) for key, value in data.items() if value}


def _ensure_symlink(link: Path, source: Path) -> bool:
    """幂等创建软链：目标已是指向 source 的软链则跳过；被其他内容占用时返回 False。"""
    source.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        try:
            if link.resolve() == source.resolve():
                return True
        except OSError:
            pass
        link.unlink()
    elif link.exists():
        logger.warning("共享池沙箱路径已被占用，跳过软链：%s", link)
        return False
    link.symlink_to(source, target_is_directory=True)
    return True


def _copy_legacy_state(plugin_dir: Path, plugin_data: Path, manifest_data: dict):
    legacy_state_paths = {"state.json", "plugin_state.json"}
    for relative in legacy_state_paths | set(manifest_data.get("preserve") or []):
        source = plugin_dir / relative
        destination = plugin_data / relative
        if source.is_file() and not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def _cleanup_failed_modules(package_name: str):
    """单插件导入失败时清理其残留模块，避免污染同池其他插件。"""
    for name in [key for key in sys.modules if key == package_name or key.startswith(package_name + ".")]:
        sys.modules.pop(name, None)


class _PoolRouteGuard:
    """纯 ASGI 中间件（前置快速拦截，HTTP 与 WebSocket）：拦截 /api/plugins/<id>/...，停用插件返回 503 / 关闭 1013，放行请求绑定插件上下文。"""

    def __init__(self, app, *, resolve, is_active):
        self.app = app
        self._resolve = resolve
        self._is_active = is_active

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        prefix = "/api/plugins/"
        if not path.startswith(prefix):
            await self.app(scope, receive, send)
            return
        target = path[len(prefix):].split("/", 1)[0]
        canonical = self._resolve(target)
        if canonical is None:
            await self.app(scope, receive, send)
            return
        if not self._is_active(canonical):
            if scope_type == "websocket":
                await WebSocketClose(code=1013, reason="plugin deactivated")(scope, receive, send)
                return
            response = JSONResponse({"detail": "plugin deactivated"}, status_code=503)
            await response(scope, receive, send)
            return
        with bind_plugin_context(canonical):
            await self.app(scope, receive, send)


def create_pool_worker(pool_id, plugins_spec, *, ipc_socket, sandbox_dir):
    """创建多插件共享 Worker 应用。

    plugins_spec 每项：plugin_id、plugin_dir、plugin_data_dir、sandbox_dir（单插件沙箱）、
    runtime_dir、ipc_token（缺省时从 NOTIFY_PLUGIN_POOL_TOKENS_JSON 读取并立即清理）。
    单个插件加载失败只记入 failed，不影响同池其他插件。
    """
    pool_id = str(pool_id)
    env_tokens = _pop_pool_tokens_from_env()
    # 共享池不得依赖单插件 IPC 令牌或单插件路径环境变量
    os.environ.pop("NOTIFY_PLUGIN_IPC_TOKEN", None)

    pool_sandbox = Path(sandbox_dir)
    pool_sandbox.mkdir(parents=True, exist_ok=True)
    pool_sandbox.chmod(0o700)
    (pool_sandbox / "conf").mkdir(exist_ok=True)
    (pool_sandbox / "plugin-data").mkdir(exist_ok=True)

    entries: dict[str, dict] = {}
    failed: dict[str, str] = {}
    clients: dict[str, IPCStoreClient] = {}
    alias_to_id: dict[str, str] = {}
    package_to_id: dict[str, str] = {}
    claimed_conf: set[str] = set()
    claimed_data: set[str] = set()

    # 第一遍：全池标识符冲突预检。按配置顺序先到先得：plugin_id、manifest_id 与包名在全池唯一，
    # 后出现的冲突插件直接记为失败并跳过，绝不覆盖已占用插件的软链、别名路由与 IPC 客户端。
    prepared = []
    reserved: dict[str, str] = {}
    reserved_packages: dict[str, str] = {}
    for index, item in enumerate(plugins_spec):
        plugin_id = str(item["plugin_id"])
        entry = {"plugin_id": plugin_id, "manifest_id": plugin_id, "version": "", "manifest": None}
        if plugin_id in entries:
            duplicate_key = f"{plugin_id}#duplicate-{index}"
            message = f"插件 ID 与同池插件重复：{plugin_id}，已跳过"
            logger.error("共享池 %s：%s", pool_id, message)
            failed[duplicate_key] = message
            continue
        try:
            plugin_dir = Path(item["plugin_dir"])
            manifest_data = json.loads((plugin_dir / "manifest.json").read_text(encoding="utf-8"))
            manifest_id = str(manifest_data.get("id") or plugin_id)
            entry.update(
                manifest_id=manifest_id,
                version=str(manifest_data.get("version") or ""),
                plugin_dir=plugin_dir,
                manifest_data=manifest_data,
            )
        except Exception as exc:
            logger.exception("共享池 %s 读取插件清单失败：%s", pool_id, plugin_id)
            failed[plugin_id] = str(exc)
            entry["error"] = str(exc)
            entries[plugin_id] = entry
            continue
        package_name = plugin_package_name(plugin_id)
        conflicts = []
        for label, name in (("plugin_id", plugin_id), ("manifest_id", manifest_id)):
            owner = reserved.get(name)
            if owner is not None:
                conflicts.append(f"{label}={name} 已被同池插件 {owner} 占用")
        if package_name in reserved_packages:
            conflicts.append(f"包名 {package_name} 与同池插件 {reserved_packages[package_name]} 冲突")
        if conflicts:
            message = "标识符冲突：" + "；".join(dict.fromkeys(conflicts)) + "，已拒绝加载以免覆盖其软链与别名"
            logger.error("共享池 %s 插件 %s %s", pool_id, plugin_id, message)
            failed[plugin_id] = message
            entry["error"] = message
            entries[plugin_id] = entry
            continue
        for name in (plugin_id, manifest_id):
            reserved[name] = plugin_id
        reserved_packages[package_name] = plugin_id
        entry["package_name"] = package_name
        entries[plugin_id] = entry
        prepared.append((item, entry))

    # 第二遍：仅为通过预检的插件建立沙箱视图与独立 IPC 客户端
    for item, entry in prepared:
        plugin_id = entry["plugin_id"]
        manifest_id = entry["manifest_id"]
        try:
            token = item.get("ipc_token") or env_tokens.get(plugin_id)
            if not token:
                raise RuntimeError("缺少插件 IPC 令牌")
            plugin_data = Path(item["plugin_data_dir"])
            plugin_data.mkdir(parents=True, exist_ok=True)
            single_sandbox = Path(item.get("sandbox_dir") or plugin_data)
            single_sandbox.mkdir(parents=True, exist_ok=True)
            runtime = Path(item["runtime_dir"]) if item.get("runtime_dir") else (plugin_data / "python")
            entry.update(plugin_data=plugin_data, runtime=runtime)

            # 共享池沙箱视图：仅暴露本插件自己的 conf/<id> 与 plugin-data/<id>（预检已保证名称不冲突）
            for key in dict.fromkeys((plugin_id, manifest_id)):
                if _ensure_symlink(pool_sandbox / "plugin-data" / key, plugin_data):
                    claimed_data.add(key)
                if _ensure_symlink(pool_sandbox / "conf" / key, single_sandbox / "conf" / key):
                    claimed_conf.add(key)

            _copy_legacy_state(entry["plugin_dir"], plugin_data, entry["manifest_data"])
            clients[plugin_id] = IPCStoreClient(
                ipc_socket,
                token,
                plugin_id,
                plugin_data,
                manifest_id=manifest_id,
            )
            package_to_id[entry["package_name"]] = plugin_id
            alias_to_id[plugin_id] = plugin_id
            alias_to_id[manifest_id] = plugin_id
        except Exception as exc:
            logger.exception("共享池 %s 准备插件失败：%s", pool_id, plugin_id)
            failed[plugin_id] = str(exc)
            entry["error"] = str(exc)

    # 清理上次运行遗留、已不属于本池插件的软链，避免继续暴露其他插件目录
    for folder, claimed in ((pool_sandbox / "conf", claimed_conf), (pool_sandbox / "plugin-data", claimed_data)):
        for child in folder.iterdir():
            if child.is_symlink() and child.name not in claimed:
                child.unlink()
                logger.info("共享池 %s 已移除过期软链：%s", pool_id, child.name)

    os.environ["WORKDIR"] = str(pool_sandbox)
    os.environ.pop("PLUGIN_DATA_DIR", None)
    os.environ.pop("PLUGIN_ID", None)

    pool_router = PoolIPCRouter(clients, alias_to_id, package_to_id)
    Server.configure(pool_router)

    log_filter = PluginLogPrefixFilter(package_to_id, alias_to_id)
    attached_handlers = []
    for handler in logging.getLogger().handlers:
        if not any(isinstance(existing, PluginLogPrefixFilter) for existing in handler.filters):
            handler.addFilter(log_filter)
            attached_handlers.append(handler)

    loader = PluginLoader(None, pool_router)
    # 共享同一个包名映射，加载过程中新增的包立即可被识别
    loader.plugin_packages = package_to_id
    app = FastAPI(title=f"Plugin Pool Worker: {pool_id}")
    loader.app = app

    state: dict[str, dict] = {
        pid: {"active": False, "setup_done": False, "loaded": False} for pid in entries
    }

    def _request_binder(plugin_id: str):
        async def _bind_request_plugin(connection: HTTPConnection):
            # 路由级双保险：覆盖非 /api/plugins/<id> 前缀与 WebSocket，停用插件一律拒绝
            if not _is_active(plugin_id):
                if connection.scope.get("type") == "websocket":
                    raise WebSocketException(code=status.WS_1013_TRY_AGAIN_LATER, reason="plugin deactivated")
                raise HTTPException(status_code=503, detail="plugin deactivated")
            # 请求级兜底绑定：中间件已绑定时保持不变；作用域仅限本次请求任务
            if current_plugin_id.get() is None:
                current_plugin_id.set(plugin_id)
            return plugin_id

        return Depends(_bind_request_plugin)

    for plugin_id, entry in entries.items():
        if plugin_id in failed:
            continue
        try:
            manifest = loader.load_one(
                entry["plugin_dir"],
                entry["runtime"],
                plugin_id_override=plugin_id,
                route_dependencies=[_request_binder(plugin_id)],
            )
            if not manifest:
                raise RuntimeError(f"plugin is disabled: {plugin_id}")
            entry["manifest"] = manifest
            entry["version"] = str(manifest.get("version") or entry["version"])
            state[plugin_id]["loaded"] = True
            logger.info("共享池 %s 已加载插件：%s", pool_id, plugin_id)
        except Exception as exc:
            logger.exception("共享池 %s 加载插件失败：%s", pool_id, plugin_id)
            failed[plugin_id] = str(exc)
            entry["error"] = str(exc)
            _cleanup_failed_modules(entry.get("package_name") or plugin_package_name(plugin_id))

    # 加载完成、调度器启动之前：所有插件均未激活，导入期注册的任务一律先置为暂停
    for plugin_id in entries:
        pause_plugin_jobs(plugin_id)

    def _resolve_target(target: str):
        """插件路由 URL 解析：别名（含 manifest_id）优先，其次规范 plugin_id。"""
        canonical = alias_to_id.get(target)
        if canonical is None and target in entries:
            canonical = target
        return canonical

    def _resolve_control(target: str):
        """控制端点解析：规范 plugin_id 精确匹配优先，避免冲突失败插件被别名映射到其他插件。"""
        if target in entries:
            return target
        return alias_to_id.get(target)

    def _is_active(plugin_id: str) -> bool:
        item = state.get(plugin_id)
        return bool(item and item["loaded"] and item["active"] and plugin_id not in failed)

    app.add_middleware(_PoolRouteGuard, resolve=_resolve_target, is_active=_is_active)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            stop_scheduler()
            pool_router.close()
            for handler in attached_handlers:
                handler.removeFilter(log_filter)

    app.router.lifespan_context = lifespan

    def _plugin_health(plugin_id: str) -> dict:
        entry = entries[plugin_id]
        ok = plugin_id not in failed and state[plugin_id]["loaded"]
        payload = {
            "status": "ok" if ok else "failed",
            "id": entry["manifest_id"],
            "version": entry["version"],
            "active": _is_active(plugin_id),
        }
        if not ok:
            payload["error"] = failed.get(plugin_id) or entry.get("error") or "not loaded"
        return payload

    @app.get("/__health")
    def health():
        return {
            "status": "ok",
            "mode": "pool",
            "pool_id": pool_id,
            "plugins": {pid: _plugin_health(pid) for pid in entries},
            "failed": dict(failed),
        }

    @app.get("/__plugins/{plugin_id}/health")
    def plugin_health(plugin_id: str):
        canonical = _resolve_control(plugin_id)
        if canonical is None:
            return JSONResponse({"detail": "plugin not found in pool"}, status_code=404)
        payload = _plugin_health(canonical)
        if payload["status"] != "ok":
            return JSONResponse(payload, status_code=503)
        return payload

    activation_lock = asyncio.Lock()

    def _pause_inactive_jobs(exclude=None):
        for other, other_state in state.items():
            if other != exclude and not _is_active(other):
                pause_plugin_jobs(other)

    def _aliases(plugin_id: str) -> set[str]:
        return {plugin_id, entries[plugin_id]["manifest_id"]}

    async def _activate_impl(target: str):
        canonical = _resolve_control(target)
        if canonical is None:
            return JSONResponse({"detail": "plugin not found in pool"}, status_code=404)
        if canonical in failed or not state[canonical]["loaded"]:
            return JSONResponse(
                {"detail": "plugin failed to load", "error": failed.get(canonical, "not loaded")},
                status_code=503,
            )
        async with activation_lock:
            item = state[canonical]
            if not item["active"] and enabled(os.environ.get("PLUGIN_TASKS_ENABLED", "1")):
                # 启动调度器之前先暂停其他未激活/失败插件的任务，消除导入期任务被误触发的时间窗
                _pause_inactive_jobs(exclude=canonical)
                if not item["setup_done"]:
                    start_scheduler()
                    await run_after_setup_hooks(logger, canonical, plugin_aliases=_aliases(canonical))
                    with bind_plugin_context(canonical):
                        await asyncio.to_thread(
                            pool_router.prune_plugin_tasks, canonical, registered_task_ids(canonical)
                        )
                    item["setup_done"] = True
                else:
                    start_scheduler()
                # 无论首次还是再次激活，都只恢复本插件的全部任务（含导入期注册的任务）
                resume_plugin_jobs(canonical)
            item["active"] = True
        return {"status": "ok", "plugin_id": canonical, "active": True}

    @app.post("/__plugins/{plugin_id}/activate")
    async def activate_plugin(plugin_id: str):
        return await _activate_impl(plugin_id)

    @app.post("/__plugins/{plugin_id}/reactivate")
    async def reactivate_plugin(plugin_id: str):
        return await _activate_impl(plugin_id)

    @app.post("/__plugins/{plugin_id}/deactivate")
    async def deactivate_plugin(plugin_id: str):
        canonical = _resolve_control(plugin_id)
        if canonical is None:
            return JSONResponse({"detail": "plugin not found in pool"}, status_code=404)
        async with activation_lock:
            pause_plugin_jobs(canonical)
            state[canonical]["active"] = False
        return {"status": "ok", "plugin_id": canonical, "active": False}

    app.state.pool_router = pool_router
    app.state.pool_failed = failed
    return app


def _load_pool_config(path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("pool_id", "ipc_socket", "sandbox_dir", "plugins"):
        if key not in data:
            raise ValueError(f"共享池配置缺少字段：{key}")
    for item in data["plugins"]:
        if "ipc_token" in item:
            raise ValueError("共享池配置文件禁止包含明文 ipc_token，请改用环境变量传入")
    return data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin-dir", default=None)
    parser.add_argument("--pool-config", default=None)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--ipc-socket", default=os.environ.get("NOTIFY_PLUGIN_IPC_SOCKET"))
    parser.add_argument("--plugin-data-dir", default=os.environ.get("PLUGIN_DATA_DIR"))
    parser.add_argument("--runtime-dir", default=None)
    parser.add_argument("--sandbox-dir", default=None)
    args = parser.parse_args()
    if not args.pool_config and not args.plugin_dir:
        parser.error("必须提供 --plugin-dir（单插件模式）或 --pool-config（共享池模式）")
    socket = Path(args.socket)
    socket.parent.mkdir(parents=True, exist_ok=True)
    socket.unlink(missing_ok=True)
    if args.pool_config:
        tokens = _pop_pool_tokens_from_env()
        for key in POOL_PRIVATE_ENV:
            os.environ.pop(key, None)
        config = _load_pool_config(args.pool_config)
        plugins_spec = []
        for item in config["plugins"]:
            spec = dict(item)
            token = tokens.get(str(spec.get("plugin_id")))
            if token:
                spec["ipc_token"] = token
            plugins_spec.append(spec)
        app = create_pool_worker(
            config["pool_id"],
            plugins_spec,
            ipc_socket=config["ipc_socket"],
            sandbox_dir=config["sandbox_dir"],
        )
        uvicorn.run(
            app,
            uds=str(socket),
            access_log=False,
            log_level=os.environ.get("LOG_LEVEL", "info").lower(),
        )
        return
    app = create_worker(
        args.plugin_dir,
        args.data_dir,
        ipc_socket=args.ipc_socket,
        ipc_token=os.environ.get("NOTIFY_PLUGIN_IPC_TOKEN"),
        plugin_data_dir=args.plugin_data_dir,
        runtime_dir=args.runtime_dir,
        sandbox_dir=args.sandbox_dir,
    )
    uvicorn.run(
        app,
        uds=str(socket),
        access_log=False,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
