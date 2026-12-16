import hashlib
import importlib
import importlib.util
import json
import logging
import os
import pkgutil
import re
import shutil
import subprocess
import sys
import types
from contextlib import nullcontext
from pathlib import Path

from fastapi import APIRouter
from fastapi.staticfiles import StaticFiles

from .plugin_pool_context import bind_plugin_context


logger = logging.getLogger(__name__)


class PluginLoader:
    def __init__(self, app, store):
        self.app = app
        self.store = store
        self.manifests = []
        # 包名 -> 规范插件 ID，供共享池 IPC 路由与日志前缀识别调用来源
        self.plugin_packages = {}

    def load(self):
        for directory in sorted(self.store.plugins_dir.iterdir()):
            if directory.name.startswith(".") or not directory.is_dir() or not (directory / "manifest.json").exists():
                continue
            try:
                self.load_one(directory)
            except Exception:
                logger.exception("plugin load failed: %s", directory.name)
        return self.manifests

    def load_one(self, directory, target=None, *, plugin_id_override=None, route_dependencies=None):
        """加载单个插件。

        plugin_id_override：共享池模式下的规范插件 ID（决定包名与上下文绑定）；
        route_dependencies：挂载插件路由时附加的依赖（共享池用于在请求进入时绑定插件上下文）。
        两者均为可选，未传时与原单插件行为一致。
        """
        if target is not None:
            target = Path(target)
        elif hasattr(self.store, "data_dir"):
            target = Path(self.store.data_dir) / "python"
        elif hasattr(self.store, "plugin_data_dir"):
            target = Path(self.store.plugin_data_dir) / "python"
        else:
            raise ValueError("plugin target directory is required")
        target.mkdir(parents=True, exist_ok=True)
        if str(target) not in sys.path:
            sys.path.insert(0, str(target))
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        for cache in directory.rglob("__pycache__"):
            shutil.rmtree(cache, ignore_errors=True)
        plugin_id = str(manifest.get("id") or directory.name)
        # 上下文绑定 ID：共享池用规范 ID；单插件 Worker 沿用 PLUGIN_ID（即 IPC 绑定身份），保证任务 ID 不变。
        # 两者都没有（非 Worker 旧路径）时不额外绑定，保持 current_plugin_id 原值与历史 system:<func> 任务 ID。
        bind_id = plugin_id_override or os.environ.get("PLUGIN_ID") or None
        canonical_id = str(bind_id or plugin_id)

        def _context():
            return bind_plugin_context(str(bind_id)) if bind_id else nullcontext()

        with _context():
            data = self.store.get_plugin_data(plugin_id)
        if data and not data.get("status"):
            logger.info("plugin disabled: %s", plugin_id)
            return None
        self._install_requirements(directory, target)
        package_name = "_notifyhub_plugin_" + re.sub(r"\W+", "_", str(plugin_id_override or plugin_id))
        self.plugin_packages[package_name] = canonical_id
        init_file = directory / "__init__.py"
        with _context():
            if init_file.exists():
                spec = importlib.util.spec_from_file_location(
                    package_name,
                    init_file,
                    submodule_search_locations=[str(directory)],
                )
                package = importlib.util.module_from_spec(spec)
                sys.modules[package_name] = package
                spec.loader.exec_module(package)
            else:
                package = types.ModuleType(package_name)
                package.__path__ = [str(directory)]
                sys.modules[package_name] = package
            modules = [package]
            for info in pkgutil.walk_packages([str(directory)], prefix=package_name + "."):
                modules.append(importlib.import_module(info.name))
        seen = set()
        for module in modules:
            for name, value in vars(module).items():
                if name.endswith("router") and isinstance(value, APIRouter) and id(value) not in seen:
                    if route_dependencies:
                        self.app.include_router(value, prefix="/api/plugins", dependencies=list(route_dependencies))
                    else:
                        self.app.include_router(value, prefix="/api/plugins")
                    seen.add(id(value))
                    logger.info("plugin route loaded: %s.%s", plugin_id, name)
        frontend = directory / "frontend"
        if frontend.is_dir():
            self.app.mount(
                f"/api/plugins/{plugin_id}/frontend",
                StaticFiles(directory=frontend, html=True),
                name=f"plugin-{plugin_id}",
            )
        self.manifests.append(manifest)
        return manifest

    def _install_requirements(self, directory, target):
        requirements = directory / "requirements.txt"
        if not requirements.exists() or os.environ.get("INSTALL_PLUGIN_REQUIREMENTS", "1") == "0":
            return
        digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        marker = target / f".{directory.name}-{digest}.installed"
        if marker.exists():
            return
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--target", str(target), "-r", str(requirements)],
            check=True,
        )
        for old in target.glob(f".{directory.name}-*.installed"):
            old.unlink()
        marker.touch()
