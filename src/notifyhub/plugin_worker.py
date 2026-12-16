import argparse
import json
import logging
import os
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from .controller.schedule import (
    pause_scheduler,
    registered_task_ids,
    resume_scheduler,
    start_scheduler,
    stop_scheduler,
)
from .controller.server import Server
from .plugin_ipc import IPCStoreClient
from .plugin_loader import PluginLoader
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin-dir", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--ipc-socket", default=os.environ.get("NOTIFY_PLUGIN_IPC_SOCKET"))
    parser.add_argument("--plugin-data-dir", default=os.environ.get("PLUGIN_DATA_DIR"))
    parser.add_argument("--runtime-dir", default=None)
    parser.add_argument("--sandbox-dir", default=None)
    args = parser.parse_args()
    socket = Path(args.socket)
    socket.parent.mkdir(parents=True, exist_ok=True)
    socket.unlink(missing_ok=True)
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
