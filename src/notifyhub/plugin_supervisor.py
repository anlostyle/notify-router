import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from fastapi import HTTPException, Request, Response

from .plugin_ipc import PluginIPCHost
from .plugin_worker import _migrate_legacy_conf
from .store import enabled, redact_secret_text


logger = logging.getLogger(__name__)

PRIVATE_ENV = {"NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN"}
SESSION_COOKIE = "notify_session"


def _strip_session_cookie(header):
    parts = [part.strip() for part in header.split(";") if part.strip()]
    return "; ".join(part for part in parts if part.split("=", 1)[0].strip() != SESSION_COOKIE)


def _friendly_worker_log(text):
    """Translate stable Uvicorn lifecycle lines while preserving diagnostics."""
    value = str(text).strip()
    if re.search(r"Started server process", value):
        pid = re.search(r"\[(\d+)\]", value)
        return f"Worker 进程已启动（PID {pid.group(1)}）" if pid else "Worker 进程已启动"
    if "Waiting for application startup" in value:
        return "等待插件启动…"
    if "Application startup complete" in value:
        return "插件启动完成"
    if "Uvicorn running on unix socket" in value:
        socket = value.split("Uvicorn running on unix socket", 1)[1].split("(", 1)[0].strip()
        return f"Worker 正在监听 Unix Socket：{socket}" if socket else "Worker 正在监听 Unix Socket"
    if value == "Shutting down" or value.endswith("Shutting down"):
        return "正在停止插件 Worker…"
    if "Application shutdown complete" in value:
        return "插件已停止"
    if "Finished server process" in value:
        return "Worker 进程已退出"
    return value


@dataclass
class PluginProcess:
    plugin_id: str
    version: str
    manifest: dict
    process: subprocess.Popen
    socket: Path
    ipc_token: str = ""


@dataclass
class PluginRuntimeState:
    desired_running: bool = False
    health_status: str = "stopped"
    restart_count: int = 0
    consecutive_health_failures: int = 0
    failure_times: list[float] = field(default_factory=list)
    next_restart_at: float | None = None
    last_error: str | None = None


class PluginSupervisor:
    def __init__(self, store):
        self.store = store
        self.runtime_dir = store.data_dir / "plugin-runtime"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        instance = hashlib.sha256(str(store.data_dir).encode()).hexdigest()[:10]
        self.socket_dir = Path(os.environ.get("PLUGIN_SOCKET_DIR", "/tmp/notify-router-plugins")) / instance
        self.socket_dir.mkdir(parents=True, exist_ok=True)
        self.ipc_host = PluginIPCHost(store, self.socket_dir / "host-ipc.sock")
        self.processes = {}
        self.manifests = []
        self.plugin_logs = {}
        self.plugin_keys = {}
        self._log_threads = {}
        self._locks_guard = threading.Lock()
        self._plugin_locks: dict[str, threading.RLock] = {}
        self._processes_lock = threading.Lock()
        self._logs_lock = threading.Lock()
        self._states: dict[str, PluginRuntimeState] = {}
        self._watchdog_guard = threading.Lock()
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    @staticmethod
    def _watchdog_interval() -> float:
        return max(0.02, float(os.environ.get("PLUGIN_WATCHDOG_INTERVAL", "15")))

    @staticmethod
    def _backoff_base() -> float:
        return max(0.0, float(os.environ.get("PLUGIN_RESTART_BACKOFF_BASE", "2")))

    @staticmethod
    def _circuit_window() -> float:
        return max(0.1, float(os.environ.get("PLUGIN_CIRCUIT_WINDOW", "300")))

    @staticmethod
    def _circuit_max_failures() -> int:
        return max(1, int(os.environ.get("PLUGIN_CIRCUIT_MAX_FAILURES", "3")))

    @staticmethod
    def _health_fail_threshold() -> int:
        return max(1, int(os.environ.get("PLUGIN_HEALTH_FAIL_THRESHOLD", "2")))

    def _lock_for(self, plugin_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._plugin_locks.get(plugin_id)
            if lock is None:
                lock = threading.RLock()
                self._plugin_locks[plugin_id] = lock
            return lock

    def _state_for(self, plugin_id: str) -> PluginRuntimeState:
        with self._processes_lock:
            state = self._states.get(plugin_id)
            if state is None:
                state = PluginRuntimeState()
                self._states[plugin_id] = state
            return state

    def _ensure_watchdog(self):
        with self._watchdog_guard:
            if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
                return
            self._watchdog_stop.clear()
            thread = threading.Thread(
                target=self._watchdog_loop,
                name="plugin-watchdog",
                daemon=True,
            )
            self._watchdog_thread = thread
            thread.start()

    def _watchdog_loop(self):
        while not self._watchdog_stop.wait(timeout=self._watchdog_interval()):
            with self._processes_lock:
                candidates = [
                    plugin_id
                    for plugin_id, state in self._states.items()
                    if state.desired_running and state.health_status != "crashed"
                ]
            for plugin_id in candidates:
                if self._watchdog_stop.is_set():
                    break
                self._check_plugin_once(plugin_id)

    def _check_plugin_once(self, plugin_id: str):
        lock = self._lock_for(plugin_id)
        if not lock.acquire(blocking=False):
            return
        try:
            if self._watchdog_stop.is_set():
                return
            state = self._state_for(plugin_id)
            if not state.desired_running or state.health_status == "crashed":
                return
            now = time.monotonic()

            if state.health_status == "restarting":
                if state.next_restart_at is not None and now < state.next_restart_at:
                    return
                state.restart_count += 1
                self._append_log(plugin_id, "WARNING", f"正在尝试第 {state.restart_count} 次自动重启 Worker")
                candidate = None
                try:
                    candidate = self._spawn(plugin_id, stop_event=self._watchdog_stop)
                    if self._watchdog_stop.is_set():
                        self._terminate(candidate)
                        return
                    self._activate(candidate)
                    with self._processes_lock:
                        self.processes[plugin_id] = candidate
                        self._sync_manifests()
                    state.health_status = "healthy"
                    state.consecutive_health_failures = 0
                    state.next_restart_at = None
                    state.last_error = None
                    self._append_log(plugin_id, "INFO", "Worker 自动重启成功")
                except Exception as exc:
                    if candidate is not None:
                        self._terminate(candidate)
                    if self._watchdog_stop.is_set():
                        return
                    self._record_failure(plugin_id, state, f"自动重启失败: {exc}", time.monotonic())
                return

            with self._processes_lock:
                item = self.processes.get(plugin_id)
            if item is None or item.process.poll() is not None:
                exit_code = item.process.returncode if item else "unknown"
                if item is not None:
                    with self._processes_lock:
                        if self.processes.get(plugin_id) is item:
                            self.processes.pop(plugin_id, None)
                            self._sync_manifests()
                    self._terminate(item)
                self._record_failure(plugin_id, state, f"Worker 进程意外退出 (code={exit_code})", now)
                return

            try:
                self._health_check(item)
                state.consecutive_health_failures = 0
            except Exception as exc:
                state.consecutive_health_failures += 1
                threshold = self._health_fail_threshold()
                if state.consecutive_health_failures >= threshold:
                    with self._processes_lock:
                        if self.processes.get(plugin_id) is item:
                            self.processes.pop(plugin_id, None)
                            self._sync_manifests()
                    self._terminate(item)
                    self._record_failure(
                        plugin_id,
                        state,
                        f"Worker 健康检查连续 {state.consecutive_health_failures} 次失败: {exc}",
                        now,
                    )
                else:
                    state.last_error = f"健康检查失败 ({state.consecutive_health_failures}/{threshold}): {exc}"
        finally:
            lock.release()

    def _record_failure(self, plugin_id: str, state: PluginRuntimeState, reason: str, now: float):
        window = self._circuit_window()
        max_failures = self._circuit_max_failures()
        base = self._backoff_base()
        state.failure_times = [t for t in state.failure_times if now - t <= window]
        state.failure_times.append(now)
        state.last_error = str(reason)
        state.consecutive_health_failures = 0
        failures = len(state.failure_times)
        if failures >= max_failures:
            state.desired_running = False
            state.health_status = "crashed"
            state.next_restart_at = None
            logger.error("plugin circuit breaker tripped (%s): %s", plugin_id, reason)
            self._append_log(
                plugin_id,
                "ERROR",
                f"插件在 {int(window)}s 内连续失败 {failures} 次，触发熔断停止重启：{reason}",
            )
            return
        delay = base * (2 ** (failures - 1))
        state.health_status = "restarting"
        state.next_restart_at = now + delay
        logger.warning(
            "plugin worker unhealthy (%s), scheduling restart in %.2fs (failure %d/%d): %s",
            plugin_id,
            delay,
            failures,
            max_failures,
            reason,
        )
        self._append_log(
            plugin_id,
            "WARNING",
            f"插件异常（{failures}/{max_failures}），将在 {delay:.2f}s 后重启：{reason}",
        )

    def _append_log(self, plugin_id, level, message):
        with self._logs_lock:
            buffer = self.plugin_logs.setdefault(plugin_id, deque(maxlen=500))
            buffer.append({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "level": level,
                "logger": f"plugin.{plugin_id}",
                "message": redact_secret_text(str(message).rstrip()),
            })

    def _read_worker_output(self, plugin_id, stream):
        try:
            for line in iter(stream.readline, ""):
                text = line.strip()
                if not text:
                    continue
                upper = text.upper()
                level_match = re.search(r"\b(CRITICAL|ERROR|WARNING|DEBUG|INFO)\b", upper)
                level = level_match.group(1) if level_match else ("ERROR" if "TRACEBACK" in upper else "INFO")
                self._append_log(plugin_id, level, _friendly_worker_log(text))
        except Exception as exc:
            self._append_log(plugin_id, "ERROR", f"日志读取失败: {exc}")
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _enabled(self, plugin_id):
        data = self.store.get_plugin_data(plugin_id)
        return not data or enabled(data.get("status", True))

    def start_all(self):
        self.ipc_host.ensure_started()
        for directory in sorted(self.store.plugins_dir.iterdir()):
            manifest_path = directory / "manifest.json"
            if not directory.is_dir() or directory.name.startswith(".") or not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.error("plugin manifest unreadable, skipped: %s (%s)", directory.name, exc)
                self._append_log(directory.name, "ERROR", f"manifest.json 无法解析，已跳过: {exc}")
                continue
            if self._enabled(str(manifest.get("id") or directory.name)):
                try:
                    self.reload(directory.name)
                except Exception:
                    logger.exception("plugin worker startup failed: %s", directory.name)
        self._ensure_watchdog()

    def _prepare_plugin_dirs(self, plugin_id: str, manifest_id: str) -> tuple[Path, Path, Path]:
        plugin_data_dir = self.store.data_dir / "plugin-data" / plugin_id
        plugin_data_dir.mkdir(parents=True, exist_ok=True)
        runtime_dir = self.runtime_dir / plugin_id / "python"
        sandbox_dir = self.store.data_dir / "plugin-sandbox" / plugin_id
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        sandbox_dir.chmod(0o700)
        _migrate_legacy_conf(self.store.data_dir, sandbox_dir, plugin_id, manifest_id)
        return plugin_data_dir, runtime_dir, sandbox_dir

    def _spawn(self, plugin_id, stop_event=None):
        self.ipc_host.ensure_started()
        directory = self.store.plugins_dir / plugin_id
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        manifest_id = str(manifest.get("id") or plugin_id)
        self.plugin_keys[manifest_id] = plugin_id
        plugin_data_dir, runtime_dir, sandbox_dir = self._prepare_plugin_dirs(plugin_id, manifest_id)

        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", plugin_id)
        socket = self.socket_dir / f"{safe[:24]}-{str(time.time_ns())[-10:]}.sock"
        ipc_token = self.ipc_host.issue_token(plugin_id, manifest_id=manifest_id)

        # 第三方插件仅通过 Host UDS IPC 访问受限数据，绝不继承管理后台或 API 凭据，也不暴露主 data_dir。
        env = {key: value for key, value in os.environ.items() if key not in PRIVATE_ENV}
        package_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join(value for value in (package_root, env.get("PYTHONPATH")) if value)
        env["WORKDIR"] = str(sandbox_dir)
        env["PLUGIN_ID"] = plugin_id
        env["PLUGIN_DATA_DIR"] = str(plugin_data_dir)
        env["NOTIFY_PLUGIN_IPC_SOCKET"] = str(self.ipc_host.socket_path)
        env["NOTIFY_PLUGIN_IPC_TOKEN"] = ipc_token

        try:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "notifyhub.plugin_worker",
                    "--plugin-dir",
                    str(directory),
                    "--socket",
                    str(socket),
                    "--ipc-socket",
                    str(self.ipc_host.socket_path),
                    "--plugin-data-dir",
                    str(plugin_data_dir),
                    "--runtime-dir",
                    str(runtime_dir),
                    "--sandbox-dir",
                    str(sandbox_dir),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception:
            self.ipc_host.revoke_token(ipc_token)
            raise

        self._append_log(plugin_id, "INFO", "Worker 启动中")
        reader = threading.Thread(
            target=self._read_worker_output,
            args=(plugin_id, process.stdout),
            name=f"plugin-log-{plugin_id}",
            daemon=True,
        )
        reader.start()
        self._log_threads[plugin_id] = reader
        candidate = PluginProcess(
            plugin_id,
            str(manifest.get("version") or ""),
            manifest,
            process,
            socket,
            ipc_token=ipc_token,
        )
        try:
            self._wait(candidate, stop_event=stop_event)
            return candidate
        except Exception:
            self._append_log(plugin_id, "ERROR", "Worker 启动失败")
            self._terminate(candidate)
            raise

    @staticmethod
    def _client(item, timeout=5):
        return httpx.Client(transport=httpx.HTTPTransport(uds=str(item.socket)), base_url="http://plugin", timeout=timeout)

    def _wait(self, item, stop_event=None):
        timeout = max(10, min(float(os.environ.get("PLUGIN_START_TIMEOUT", "120")), 300))
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError(f"supervisor stopping during startup: {item.plugin_id}")
            if item.process.poll() is not None:
                raise RuntimeError(f"plugin worker exited during startup: {item.plugin_id}")
            try:
                with self._client(item) as client:
                    response = client.get("/__health")
                    response.raise_for_status()
                    return
            except (OSError, httpx.HTTPError) as exc:
                last_error = exc
                if stop_event is not None:
                    if stop_event.wait(0.2):
                        raise RuntimeError(f"supervisor stopping during startup: {item.plugin_id}")
                else:
                    time.sleep(0.2)
        raise RuntimeError(f"plugin worker health timeout: {item.plugin_id}: {last_error}")

    def _health_check(self, item):
        with self._client(item, 3) as client:
            response = client.get("/__health")
            response.raise_for_status()

    def _activate(self, item):
        with self._client(item, 30) as client:
            response = client.post("/__activate")
            response.raise_for_status()

    def _deactivate(self, item):
        with self._client(item, 15) as client:
            response = client.post("/__deactivate")
            response.raise_for_status()

    def _reactivate(self, item):
        with self._client(item, 15) as client:
            response = client.post("/__reactivate")
            response.raise_for_status()

    def _terminate(self, item):
        try:
            if item.process.poll() is None:
                item.process.terminate()
                try:
                    item.process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    item.process.kill()
                    item.process.wait(timeout=3)
        finally:
            item.socket.unlink(missing_ok=True)
            self.ipc_host.revoke_token(item.ipc_token)

    def _sync_manifests(self):
        self.manifests[:] = [
            item.manifest
            for item in sorted(self.processes.values(), key=lambda value: value.plugin_id)
        ]

    def reload(self, plugin_id):
        with self._lock_for(plugin_id):
            state = self._state_for(plugin_id)
            try:
                candidate = self._spawn(plugin_id)
            except Exception as exc:
                state.last_error = str(exc)
                raise

            with self._processes_lock:
                old = self.processes.get(plugin_id)
            deactivated_old = False
            if old and old.process.poll() is None:
                try:
                    self._deactivate(old)
                    deactivated_old = True
                except Exception as exc:
                    logger.warning("停用旧插件 Worker 失败，将继续切换候选实例 (%s): %s", plugin_id, exc)

            try:
                self._activate(candidate)
            except Exception as exc:
                self._terminate(candidate)
                if old and old.process.poll() is None and deactivated_old:
                    try:
                        self._reactivate(old)
                    except Exception:
                        logger.exception("恢复旧插件 Worker 失败: %s", plugin_id)
                state.last_error = str(exc)
                raise

            with self._processes_lock:
                self.processes[plugin_id] = candidate
                self._sync_manifests()

            state.desired_running = True
            state.health_status = "healthy"
            state.restart_count = 0
            state.consecutive_health_failures = 0
            state.failure_times.clear()
            state.next_restart_at = None
            state.last_error = None

            if old:
                self._terminate(old)

            self._ensure_watchdog()
            return {"id": plugin_id, "version": candidate.version, "hot_applied": True, "restart_required": False}

    def stop(self, plugin_id):
        with self._lock_for(plugin_id):
            state = self._state_for(plugin_id)
            state.desired_running = False
            state.health_status = "stopped"
            state.next_restart_at = None
            state.consecutive_health_failures = 0
            with self._processes_lock:
                item = self.processes.pop(plugin_id, None)
                self._sync_manifests()
            if item:
                self._append_log(plugin_id, "INFO", "Worker 已停止")
                self._terminate(item)

    def stop_all(self):
        self._watchdog_stop.set()
        with self._watchdog_guard:
            thread = self._watchdog_thread
            self._watchdog_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        with self._processes_lock:
            plugin_ids = sorted(set(self.processes) | set(self._states))
        for plugin_id in plugin_ids:
            self.stop(plugin_id)
        self.ipc_host.stop()

    def manifest_for(self, plugin_id):
        with self._processes_lock:
            item = self.processes.get(plugin_id)
            if not item:
                item = next((value for value in self.processes.values() if str(value.manifest.get("id") or "") == plugin_id), None)
            return item.manifest if item else None

    def _resolve_canonical_id(self, plugin_id: str) -> tuple[str, PluginProcess | None]:
        with self._processes_lock:
            item = self.processes.get(plugin_id)
            if item:
                return item.plugin_id, item
            item = next((value for value in self.processes.values() if str(value.manifest.get("id") or "") == plugin_id), None)
            if item:
                return item.plugin_id, item
            canonical = plugin_id if plugin_id in self._states else self.plugin_keys.get(plugin_id, plugin_id)
            return canonical, None

    def status(self, plugin_id):
        canonical_id, item = self._resolve_canonical_id(plugin_id)
        running = bool(item and item.process.poll() is None)
        version = item.version if item else None
        with self._processes_lock:
            state = self._states.get(canonical_id)
            if state is not None:
                health_status = state.health_status
                restart_count = state.restart_count
                last_error = state.last_error
            else:
                health_status = "healthy" if running else "stopped"
                restart_count = 0
                last_error = None
        return {
            "running": running,
            "version": version,
            "health_status": health_status,
            "restart_count": restart_count,
            "last_error": last_error,
        }

    def logs(self, plugin_id, limit=200):
        with self._logs_lock:
            key = plugin_id
            if key not in self.plugin_logs:
                with self._processes_lock:
                    item = next((value for value in self.processes.values() if str(value.manifest.get("id") or "") == plugin_id), None)
                key = item.plugin_id if item else self.plugin_keys.get(plugin_id, plugin_id)
            items = list(self.plugin_logs.get(key, ()))
        return items[-max(1, min(int(limit), 500)):]

    async def proxy(self, plugin_id, path, request: Request):
        with self._processes_lock:
            item = self.processes.get(plugin_id)
            if not item:
                item = next((value for value in self.processes.values() if str(value.manifest.get("id") or "") == plugin_id), None)
        if not item or item.process.poll() is not None:
            raise HTTPException(503, "plugin worker unavailable")
        transport = httpx.AsyncHTTPTransport(uds=str(item.socket))
        headers = {key: value for key, value in request.headers.items() if key.lower() not in {"host", "content-length", "connection", "cookie"}}
        cookie = _strip_session_cookie(request.headers.get("cookie", ""))
        if cookie:
            headers["cookie"] = cookie
        async with httpx.AsyncClient(transport=transport, base_url="http://plugin", timeout=60) as client:
            response = await client.request(request.method, f"/api/plugins/{plugin_id}/{path}", params=request.query_params, content=await request.body(), headers=headers)
        output_headers = {key: value for key, value in response.headers.items() if key.lower() not in {"content-length", "connection", "transfer-encoding"}}
        return Response(response.content, status_code=response.status_code, headers=output_headers, media_type=response.headers.get("content-type"))
