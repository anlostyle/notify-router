import hashlib
import json
import logging
import os
import re
import secrets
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
from .plugin_pool_context import plugin_package_name
from .plugin_worker import POOL_TOKENS_ENV, _migrate_legacy_conf
from .store import enabled, redact_secret_text


logger = logging.getLogger(__name__)

PRIVATE_ENV = {"NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN"}
# 共享池子进程额外剔除的单插件专属变量（令牌只经 NOTIFY_PLUGIN_POOL_TOKENS_JSON 传入）
POOL_EXTRA_STRIP_ENV = {"NOTIFY_PLUGIN_IPC_TOKEN", "PLUGIN_ID", "PLUGIN_DATA_DIR", POOL_TOKENS_ENV}
SESSION_COOKIE = "notify_session"
WORKER_MODES = ("isolated", "shared")
DEFAULT_WORKER_MODE = "isolated"
DEFAULT_POOL_ID = "shared-default"
# Worker 日志中插件归属前缀（与 plugin_pool_context.PluginLogPrefixFilter 契约一致）
_PLUGIN_LOG_PREFIX = re.compile(r"\[plugin:([^\]\s]+)\] ")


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


def _has_requirements(directory: Path) -> bool:
    """插件目录存在含有效依赖行（非空、非注释）的 requirements.txt。"""
    path = Path(directory) / "requirements.txt"
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return any(line.strip() and not line.strip().startswith("#") for line in text.splitlines())


@dataclass
class PluginProcess:
    """单插件运行实例。共享池成员的实例是池进程的“视图”：process / socket 与池共享，pool_id 非空。"""

    plugin_id: str
    version: str
    manifest: dict
    process: subprocess.Popen
    socket: Path
    ipc_token: str = ""
    pool_id: str | None = None


@dataclass
class PluginPool:
    """共享 Worker 池进程：一个受监管子进程内运行多个受信任零依赖插件。"""

    pool_id: str
    process: subprocess.Popen
    socket: Path
    config_path: Path
    members: list[str]
    manifests: dict[str, dict]
    ipc_tokens: dict[str, str]
    plugin_ids: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    views: dict[str, PluginProcess] = field(default_factory=dict)
    is_pool: bool = True

    @property
    def plugin_id(self) -> str:
        # 供 _wait 等通用逻辑输出诊断信息
        return f"pool:{self.pool_id}"


@dataclass
class PluginRuntimeState:
    desired_running: bool = False
    health_status: str = "stopped"
    restart_count: int = 0
    consecutive_health_failures: int = 0
    failure_times: list[float] = field(default_factory=list)
    next_restart_at: float | None = None
    last_error: str | None = None


@dataclass
class PoolRuntimeState:
    health_status: str = "healthy"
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
        # plugin_id -> 运行实例（独享 Worker 或共享池视图），对外兼容
        self.processes = {}
        self.manifests = []
        self.plugin_logs = {}
        # 共享池公共日志缓冲（无插件前缀的行）
        self.pool_logs = {}
        self.plugin_keys = {}
        self._log_threads = {}
        self._locks_guard = threading.Lock()
        self._plugin_locks: dict[str, threading.RLock] = {}
        self._processes_lock = threading.Lock()
        self._logs_lock = threading.Lock()
        self._states: dict[str, PluginRuntimeState] = {}
        # 共享池：pool_id -> 池进程；plugin_id -> 所属 pool_id（期望由该池托管的插件，含池重启中的成员）
        self.pools: dict[str, PluginPool] = {}
        self._plugin_to_pool: dict[str, str] = {}
        self._pool_states: dict[str, PoolRuntimeState] = {}
        # 共享池变更串行锁。加锁顺序固定为：插件锁 -> 池锁，Watchdog 只以非阻塞方式获取池锁
        self._pool_lock = threading.RLock()
        # 运行期因共享池连续崩溃被强制降级为独享 Worker 的插件（进程生命周期内有效）
        self._forced_isolated: set[str] = set()
        # 最近一次判定的运行模式，用于状态展示
        self._plugin_modes: dict[str, str] = {}
        self._invalid_mode_warned: set[str] = set()
        self._watchdog_guard = threading.Lock()
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # 可调参数
    # ------------------------------------------------------------------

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

    @staticmethod
    def _pool_degrade_threshold() -> int:
        """共享池在熔断窗口内崩溃达到该次数即拆回独享 Worker（默认 2 次）。"""
        try:
            return max(1, int(os.environ.get("PLUGIN_POOL_DEGRADE_AFTER", "2")))
        except ValueError:
            return 2

    def _global_worker_mode(self) -> str:
        raw = os.environ.get("PLUGIN_WORKER_MODE", DEFAULT_WORKER_MODE)
        mode = str(raw or "").strip().lower() or DEFAULT_WORKER_MODE
        if mode not in WORKER_MODES:
            if mode not in self._invalid_mode_warned:
                self._invalid_mode_warned.add(mode)
                logger.warning("PLUGIN_WORKER_MODE=%r 非法，已回退为 isolated（可选值：isolated / shared）", raw)
            return DEFAULT_WORKER_MODE
        return mode

    # ------------------------------------------------------------------
    # 运行模式判定
    # ------------------------------------------------------------------

    def _worker_overrides(self) -> dict:
        try:
            overrides = (self.store.config.get("app", {}) or {}).get("plugin_worker_overrides") or {}
        except Exception:
            logger.debug("读取 plugin_worker_overrides 失败，按无覆盖处理", exc_info=True)
            return {}
        return overrides if isinstance(overrides, dict) else {}

    def _resolve_worker_mode(self, plugin_id: str, directory: Path, manifest: dict) -> str:
        """单插件运行模式：强制降级 > 配置覆盖 > manifest 声明 isolated > requirements.txt > 全局默认。

        manifest 只允许把自己降级为 isolated，绝不允许插件自我提权进入 shared。
        """
        manifest_id = str((manifest or {}).get("id") or plugin_id)
        if plugin_id in self._forced_isolated or manifest_id in self._forced_isolated:
            return "isolated"
        overrides = self._worker_overrides()
        for key in (plugin_id, manifest_id):
            value = str(overrides.get(key) or "").strip().lower()
            if value in WORKER_MODES:
                return value
        if str((manifest or {}).get("worker") or "").strip().lower() == "isolated":
            return "isolated"
        if _has_requirements(directory):
            return "isolated"
        return self._global_worker_mode()

    @staticmethod
    def _identifiers(plugin_id: str, manifest: dict) -> tuple[set[str], str]:
        manifest_id = str((manifest or {}).get("id") or plugin_id)
        return {plugin_id, manifest_id}, plugin_package_name(plugin_id)

    def _pool_conflict(self, plugin_id: str, manifest: dict, others: list[tuple[str, dict]]) -> str | None:
        """检查插件与同池其他成员的 plugin_id / manifest_id / 包名是否冲突，返回冲突说明。"""
        names, package = self._identifiers(plugin_id, manifest)
        for other_id, other_manifest in others:
            if other_id == plugin_id:
                continue
            other_names, other_package = self._identifiers(other_id, other_manifest)
            overlap = names & other_names
            if overlap:
                return f"标识符 {sorted(overlap)} 与同池插件 {other_id} 冲突"
            if package == other_package:
                return f"包名 {package} 与同池插件 {other_id} 冲突"
        return None

    def _read_manifest(self, plugin_id: str) -> tuple[Path, dict]:
        directory = self.store.plugins_dir / plugin_id
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        return directory, manifest

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------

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

    def _pool_state_for(self, pool_id: str) -> PoolRuntimeState:
        with self._processes_lock:
            state = self._pool_states.get(pool_id)
            if state is None:
                state = PoolRuntimeState()
                self._pool_states[pool_id] = state
            return state

    def _pool_members(self, pool_id: str) -> list[str]:
        with self._processes_lock:
            return sorted(pid for pid, owner in self._plugin_to_pool.items() if owner == pool_id)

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
                pool_ids = sorted(set(self._plugin_to_pool.values()))
                candidates = [
                    plugin_id
                    for plugin_id, state in self._states.items()
                    if state.desired_running
                    and state.health_status != "crashed"
                    and plugin_id not in self._plugin_to_pool
                ]
            for pool_id in pool_ids:
                if self._watchdog_stop.is_set():
                    break
                try:
                    self._check_pool_once(pool_id)
                except Exception:
                    logger.exception("共享池 Watchdog 检查异常：%s", pool_id)
            for plugin_id in candidates:
                if self._watchdog_stop.is_set():
                    break
                self._check_plugin_once(plugin_id)

    # ------------------------------------------------------------------
    # 独享 Worker 健康检查
    # ------------------------------------------------------------------

    def _check_plugin_once(self, plugin_id: str):
        lock = self._lock_for(plugin_id)
        if not lock.acquire(blocking=False):
            return
        try:
            if self._watchdog_stop.is_set():
                return
            with self._processes_lock:
                if plugin_id in self._plugin_to_pool:
                    # 共享池成员由池级 Watchdog 统一托管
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
                        old = self.processes.get(plugin_id)
                        self.processes[plugin_id] = candidate
                        self._plugin_modes[plugin_id] = "isolated"
                        self._sync_manifests()
                    if old is not None and old is not candidate and not old.pool_id:
                        self._terminate(old)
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
            if item is not None and item.pool_id:
                return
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

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------

    @staticmethod
    def _log_entry(logger_name, level, message):
        return {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "level": level,
            "logger": logger_name,
            "message": redact_secret_text(str(message).rstrip()),
        }

    def _append_log(self, plugin_id, level, message):
        with self._logs_lock:
            buffer = self.plugin_logs.setdefault(plugin_id, deque(maxlen=500))
            buffer.append(self._log_entry(f"plugin.{plugin_id}", level, message))

    def _append_pool_log(self, pool_id, members, level, message):
        """共享池公共日志：写入池公共缓冲，并以 [shared] 标记同步追加到池内各插件日志。"""
        with self._logs_lock:
            self.pool_logs.setdefault(pool_id, deque(maxlen=500)).append(
                self._log_entry(f"plugin-pool.{pool_id}", level, message)
            )
            for plugin_id in members:
                self.plugin_logs.setdefault(plugin_id, deque(maxlen=500)).append(
                    self._log_entry(f"plugin.{plugin_id}", level, f"[shared] {message}")
                )

    @staticmethod
    def _line_level(text):
        upper = text.upper()
        level_match = re.search(r"\b(CRITICAL|ERROR|WARNING|DEBUG|INFO)\b", upper)
        return level_match.group(1) if level_match else ("ERROR" if "TRACEBACK" in upper else "INFO")

    def _read_worker_output(self, plugin_id, stream, pool=None):
        """读取 Worker 输出。共享池按 [plugin:<id>] 前缀分流到对应插件，无前缀行写入公共缓冲并同步到各成员。"""
        try:
            for line in iter(stream.readline, ""):
                text = line.strip()
                if not text:
                    continue
                level = self._line_level(text)
                if pool is None:
                    self._append_log(plugin_id, level, _friendly_worker_log(text))
                    continue
                match = _PLUGIN_LOG_PREFIX.search(text)
                owner = match.group(1) if match else None
                if owner is not None and owner in pool.members:
                    cleaned = (text[: match.start()] + text[match.end():]).strip()
                    self._append_log(owner, level, _friendly_worker_log(cleaned))
                else:
                    self._append_pool_log(pool.pool_id, pool.members, level, _friendly_worker_log(text))
        except Exception as exc:
            if pool is None:
                self._append_log(plugin_id, "ERROR", f"日志读取失败: {exc}")
            else:
                self._append_pool_log(pool.pool_id, pool.members, "ERROR", f"日志读取失败: {exc}")
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _enabled(self, plugin_id):
        data = self.store.get_plugin_data(plugin_id)
        return not data or enabled(data.get("status", True))

    # ------------------------------------------------------------------
    # 启动
    # ------------------------------------------------------------------

    def start_all(self):
        self.ipc_host.ensure_started()
        entries: list[tuple[str, dict]] = []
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
                entries.append((directory.name, manifest))

        # 按目录名确定性排序分流：先到者留在共享池，标识符冲突的后到者降级为独享 Worker
        shared: list[tuple[str, dict]] = []
        isolated: list[str] = []
        with self._processes_lock:
            existing = [pid for pid, owner in self._plugin_to_pool.items() if owner == DEFAULT_POOL_ID]
        existing_entries = []
        for pid in sorted(existing):
            item = self.processes.get(pid)
            existing_entries.append((pid, item.manifest if item else {"id": pid}))
        for plugin_id, manifest in entries:
            mode = self._resolve_worker_mode(plugin_id, self.store.plugins_dir / plugin_id, manifest)
            if mode == "shared":
                conflict = self._pool_conflict(plugin_id, manifest, existing_entries + shared)
                if conflict:
                    logger.warning("插件 %s %s，已自动降级为独享 Worker", plugin_id, conflict)
                    self._append_log(plugin_id, "WARNING", f"{conflict}，已自动降级为独享 Worker")
                    mode = "isolated"
            if mode == "shared":
                shared.append((plugin_id, manifest))
            else:
                isolated.append(plugin_id)

        # 先起共享池：后续独享插件 reload 时的冲突判定需要看到已入池成员
        if shared:
            try:
                self._start_shared_batch(DEFAULT_POOL_ID, [pid for pid, _ in shared])
            except Exception:
                logger.exception("共享池启动失败：%s", DEFAULT_POOL_ID)
        for plugin_id in isolated:
            try:
                self.reload(plugin_id)
            except Exception:
                logger.exception("plugin worker startup failed: %s", plugin_id)
        self._ensure_watchdog()

    def _start_shared_batch(self, pool_id: str, plugin_ids: list[str]):
        """启动期批量入池：单插件加载失败只标记 crashed，不阻塞其他插件；整池无法启动时拆回独享 Worker。"""
        locks = [self._lock_for(pid) for pid in sorted(plugin_ids)]
        for lock in locks:
            lock.acquire()
        try:
            with self._pool_lock:
                members = sorted(set(self._pool_members(pool_id)) | set(plugin_ids))
                try:
                    candidate, failures = self._apply_pool_change(pool_id, members, strict=False)
                except Exception as exc:
                    logger.exception("共享池 %s 整体启动失败，拆回独享 Worker", pool_id)
                    for pid in plugin_ids:
                        self._append_log(pid, "ERROR", f"共享池启动失败，改为独享 Worker：{exc}")
                    self._forced_isolated.update(plugin_ids)
                    fallback = list(plugin_ids)
                else:
                    fallback = []
                    for pid in plugin_ids:
                        state = self._state_for(pid)
                        if pid in failures:
                            self._mark_crashed(pid, state, failures[pid])
                        else:
                            self._mark_healthy(state)
        finally:
            for lock in reversed(locks):
                lock.release()
        for pid in fallback:
            try:
                self.reload(pid)
            except Exception:
                logger.exception("plugin worker startup failed: %s", pid)

    @staticmethod
    def _mark_healthy(state: PluginRuntimeState):
        state.desired_running = True
        state.health_status = "healthy"
        state.restart_count = 0
        state.consecutive_health_failures = 0
        state.failure_times.clear()
        state.next_restart_at = None
        state.last_error = None

    def _mark_crashed(self, plugin_id: str, state: PluginRuntimeState, reason: str):
        state.desired_running = False
        state.health_status = "crashed"
        state.next_restart_at = None
        state.last_error = str(reason)
        self._append_log(plugin_id, "ERROR", f"插件在共享池中加载/激活失败：{reason}")

    def _prepare_plugin_dirs(self, plugin_id: str, manifest_id: str) -> tuple[Path, Path, Path]:
        plugin_data_dir = self.store.data_dir / "plugin-data" / plugin_id
        plugin_data_dir.mkdir(parents=True, exist_ok=True)
        runtime_dir = self.runtime_dir / plugin_id / "python"
        sandbox_dir = self.store.data_dir / "plugin-sandbox" / plugin_id
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        sandbox_dir.chmod(0o700)
        _migrate_legacy_conf(self.store.data_dir, sandbox_dir, plugin_id, manifest_id)
        return plugin_data_dir, runtime_dir, sandbox_dir

    def _base_env(self) -> dict:
        env = {key: value for key, value in os.environ.items() if key not in PRIVATE_ENV}
        package_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join(value for value in (package_root, env.get("PYTHONPATH")) if value)
        env["NOTIFY_PLUGIN_IPC_SOCKET"] = str(self.ipc_host.socket_path)
        return env

    def _spawn(self, plugin_id, stop_event=None):
        """启动单插件独享 Worker。"""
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
        env = self._base_env()
        env.pop(POOL_TOKENS_ENV, None)
        env["WORKDIR"] = str(sandbox_dir)
        env["PLUGIN_ID"] = plugin_id
        env["PLUGIN_DATA_DIR"] = str(plugin_data_dir)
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

    def _spawn_pool(self, pool_id: str, members: list[str], *, strict: bool, stop_event=None) -> PluginPool:
        """启动共享池候选进程并等待就绪。

        strict=True 时任一成员加载失败即判定候选池失败并抛错（热重载/卸载重建，保持旧池继续服役）；
        strict=False 时（启动期、池自动重启）失败成员记入 pool.failed，其余成员照常上线。
        """
        self.ipc_host.ensure_started()
        manifests: dict[str, dict] = {}
        tokens: dict[str, str] = {}
        specs = []
        try:
            for plugin_id in members:
                directory, manifest = self._read_manifest(plugin_id)
                manifest_id = str(manifest.get("id") or plugin_id)
                self.plugin_keys[manifest_id] = plugin_id
                plugin_data_dir, runtime_dir, sandbox_dir = self._prepare_plugin_dirs(plugin_id, manifest_id)
                manifests[plugin_id] = manifest
                tokens[plugin_id] = self.ipc_host.issue_token(plugin_id, manifest_id=manifest_id)
                specs.append(
                    {
                        "plugin_id": plugin_id,
                        "plugin_dir": str(directory),
                        "plugin_data_dir": str(plugin_data_dir),
                        "sandbox_dir": str(sandbox_dir),
                        "runtime_dir": str(runtime_dir),
                    }
                )
        except Exception:
            for token in tokens.values():
                self.ipc_host.revoke_token(token)
            raise

        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", pool_id)
        nonce = secrets.token_hex(4)
        socket = self.socket_dir / f"pool-{safe[:16]}-{nonce}.sock"
        config_path = self.socket_dir / f"pool-{safe}-{nonce}.json"
        # 共享池沙箱：仅含各成员 conf/<id> 与 plugin-data/<id> 软链，绝不指向主控 data_dir
        pool_sandbox = self.store.data_dir / "plugin-pool-sandbox" / safe
        pool_sandbox.mkdir(parents=True, exist_ok=True)
        pool_sandbox.chmod(0o700)
        # 池配置文件严禁包含任何 ipc_token；以 0600 独占创建
        payload = json.dumps(
            {
                "pool_id": pool_id,
                "ipc_socket": str(self.ipc_host.socket_path),
                "sandbox_dir": str(pool_sandbox),
                "plugins": specs,
            },
            ensure_ascii=False,
        )
        try:
            fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
        except Exception:
            for token in tokens.values():
                self.ipc_host.revoke_token(token)
            raise

        env = self._base_env()
        for key in POOL_EXTRA_STRIP_ENV:
            env.pop(key, None)
        env["WORKDIR"] = str(pool_sandbox)
        # 各插件令牌只经环境变量传入，Worker 读取后立即 pop，绝不进入命令行或磁盘
        env[POOL_TOKENS_ENV] = json.dumps(tokens)

        try:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "notifyhub.plugin_worker",
                    "--socket",
                    str(socket),
                    "--pool-config",
                    str(config_path),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception:
            config_path.unlink(missing_ok=True)
            for token in tokens.values():
                self.ipc_host.revoke_token(token)
            raise
        finally:
            env.pop(POOL_TOKENS_ENV, None)

        pool = PluginPool(
            pool_id=pool_id,
            process=process,
            socket=socket,
            config_path=config_path,
            members=list(members),
            manifests=manifests,
            ipc_tokens=tokens,
        )
        self._append_pool_log(pool_id, pool.members, "INFO", f"共享池 Worker 启动中（成员：{', '.join(members)}）")
        reader = threading.Thread(
            target=self._read_worker_output,
            args=(pool.plugin_id, process.stdout),
            kwargs={"pool": pool},
            name=f"plugin-pool-log-{pool_id}",
            daemon=True,
        )
        reader.start()
        self._log_threads[pool.plugin_id] = reader
        try:
            self._wait(pool, stop_event=stop_event)
            with self._client(pool) as client:
                health = client.get("/__health").json()
            plugins = health.get("plugins") or {}
            reported_failed = health.get("failed") or {}
            loaded, failed = [], {}
            for plugin_id in members:
                info = plugins.get(plugin_id) or {}
                if info.get("status") == "ok" and plugin_id not in reported_failed:
                    loaded.append(plugin_id)
                else:
                    failed[plugin_id] = str(
                        reported_failed.get(plugin_id) or info.get("error") or "插件未在共享池中加载"
                    )
            if strict and failed:
                detail = "; ".join(f"{pid}: {err}" for pid, err in failed.items())
                raise RuntimeError(f"共享池候选实例中插件加载失败：{detail}")
            for plugin_id, error in failed.items():
                self._append_log(plugin_id, "ERROR", f"共享池加载插件失败：{error}")
            pool.plugin_ids = loaded
            pool.failed = failed
            for plugin_id in loaded:
                manifest = manifests[plugin_id]
                pool.views[plugin_id] = PluginProcess(
                    plugin_id,
                    str((plugins.get(plugin_id) or {}).get("version") or manifest.get("version") or ""),
                    manifest,
                    process,
                    socket,
                    ipc_token=tokens[plugin_id],
                    pool_id=pool_id,
                )
            return pool
        except Exception:
            self._append_pool_log(pool_id, pool.members, "ERROR", "共享池 Worker 启动失败")
            self._terminate_pool(pool)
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
        if getattr(item, "pool_id", None):
            return self._pool_call(item, item.plugin_id, "activate", 30)
        with self._client(item, 30) as client:
            response = client.post("/__activate")
            response.raise_for_status()

    def _deactivate(self, item):
        if getattr(item, "pool_id", None):
            return self._pool_call(item, item.plugin_id, "deactivate", 15)
        with self._client(item, 15) as client:
            response = client.post("/__deactivate")
            response.raise_for_status()

    def _reactivate(self, item):
        if getattr(item, "pool_id", None):
            return self._pool_call(item, item.plugin_id, "reactivate", 15)
        with self._client(item, 15) as client:
            response = client.post("/__reactivate")
            response.raise_for_status()

    def _pool_call(self, pool_or_view, plugin_id: str, action: str, timeout: float):
        """调用共享池内单插件控制端点：activate / reactivate / deactivate。"""
        with self._client(pool_or_view, timeout) as client:
            response = client.post(f"/__plugins/{plugin_id}/{action}")
            response.raise_for_status()

    def _terminate(self, item):
        if isinstance(item, PluginPool):
            return self._terminate_pool(item)
        if item.pool_id:
            # 共享池视图绝不能单独终止整个池进程；只吊销该插件令牌
            logger.warning("忽略对共享池成员视图的终止请求：%s（池 %s）", item.plugin_id, item.pool_id)
            return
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

    def _terminate_pool(self, pool: PluginPool):
        """终止共享池进程，按该池具体令牌值吊销（绝不按 plugin_id 撤销，避免误杀新池令牌），清理 socket 与配置文件。"""
        try:
            if pool.process.poll() is None:
                pool.process.terminate()
                try:
                    pool.process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    pool.process.kill()
                    pool.process.wait(timeout=3)
        finally:
            pool.socket.unlink(missing_ok=True)
            pool.config_path.unlink(missing_ok=True)
            for token in pool.ipc_tokens.values():
                self.ipc_host.revoke_token(token)

    def _sync_manifests(self):
        self.manifests[:] = [
            item.manifest
            for item in sorted(self.processes.values(), key=lambda value: value.plugin_id)
        ]

    # ------------------------------------------------------------------
    # 共享池蓝绿切换
    # ------------------------------------------------------------------

    def _apply_pool_change(
        self,
        pool_id: str,
        new_members: list[str],
        *,
        strict: bool,
        old_isolated: dict[str, PluginProcess] | None = None,
        new_isolated: dict[str, PluginProcess] | None = None,
        stop_event=None,
    ) -> tuple[PluginPool | None, dict[str, str]]:
        """蓝绿切换共享池（调用方须持有 _pool_lock）。

        顺序：启动并验活候选池 → 停用旧池全部在役插件与 old_isolated（防定时任务双跑）→
        激活候选池全部插件与 new_isolated → 原子切换映射 → 终止旧池并按旧令牌值吊销。
        激活失败时终止候选实例、恢复旧实例后抛错，由外层触发目录回滚。
        返回 (新池或 None, 加载/激活失败的成员)。
        """
        old_isolated = old_isolated or {}
        new_isolated = new_isolated or {}
        with self._processes_lock:
            old_pool = self.pools.get(pool_id)
            old_active = [
                pid for pid in (old_pool.plugin_ids if old_pool else [])
                if self._plugin_to_pool.get(pid) == pool_id and self.processes.get(pid) is old_pool.views.get(pid)
            ]
        old_alive = old_pool is not None and old_pool.process.poll() is None

        candidate = None
        try:
            if new_members:
                candidate = self._spawn_pool(pool_id, sorted(new_members), strict=strict, stop_event=stop_event)
        except Exception:
            for item in new_isolated.values():
                self._terminate(item)
            raise
        failures: dict[str, str] = dict(candidate.failed) if candidate else {}

        deactivated: list[str] = []
        if old_alive:
            for pid in old_active:
                try:
                    self._pool_call(old_pool, pid, "deactivate", 15)
                    deactivated.append(pid)
                except Exception as exc:
                    logger.warning("停用旧共享池插件失败，将继续切换候选实例 (%s): %s", pid, exc)
        deactivated_isolated: dict[str, PluginProcess] = {}
        for pid, item in old_isolated.items():
            if item.process.poll() is None:
                try:
                    self._deactivate(item)
                    deactivated_isolated[pid] = item
                except Exception as exc:
                    logger.warning("停用旧插件 Worker 失败，将继续切换候选实例 (%s): %s", pid, exc)

        activated: list[str] = []
        try:
            if candidate is not None:
                for pid in list(candidate.plugin_ids):
                    try:
                        self._pool_call(candidate, pid, "activate", 30)
                        activated.append(pid)
                    except Exception as exc:
                        if strict:
                            raise RuntimeError(f"共享池候选实例激活插件失败：{pid}: {exc}") from exc
                        failures[pid] = f"激活失败: {exc}"
                        try:
                            self._pool_call(candidate, pid, "deactivate", 15)
                        except Exception:
                            pass
            for item in new_isolated.values():
                self._activate(item)
        except Exception:
            if candidate is not None:
                self._terminate_pool(candidate)
            for item in new_isolated.values():
                self._terminate(item)
            for pid in deactivated:
                try:
                    self._pool_call(old_pool, pid, "reactivate", 15)
                except Exception:
                    logger.exception("恢复旧共享池插件失败: %s", pid)
            for pid, item in deactivated_isolated.items():
                try:
                    self._reactivate(item)
                except Exception:
                    logger.exception("恢复旧插件 Worker 失败: %s", pid)
            raise

        with self._processes_lock:
            if old_pool is not None:
                for pid, view in old_pool.views.items():
                    if self.processes.get(pid) is view:
                        self.processes.pop(pid, None)
            if candidate is not None and activated:
                candidate.plugin_ids = list(activated)
                self.pools[pool_id] = candidate
            else:
                self.pools.pop(pool_id, None)
            for pid in new_members:
                if pid in activated:
                    self.processes[pid] = candidate.views[pid]
                    self._plugin_to_pool[pid] = pool_id
                    self._plugin_modes[pid] = "shared"
                elif self._plugin_to_pool.get(pid) == pool_id:
                    self._plugin_to_pool.pop(pid, None)
            for pid, item in new_isolated.items():
                self.processes[pid] = item
                if self._plugin_to_pool.get(pid) == pool_id:
                    self._plugin_to_pool.pop(pid, None)
                self._plugin_modes[pid] = "isolated"
            for pid, item in old_isolated.items():
                if self.processes.get(pid) is item:
                    self.processes.pop(pid, None)
            self._sync_manifests()

        if candidate is not None and not activated:
            self._terminate_pool(candidate)
            candidate = None
        if old_pool is not None:
            self._append_pool_log(pool_id, old_pool.members, "INFO", "旧共享池实例已下线")
            self._terminate_pool(old_pool)
        for item in old_isolated.values():
            self._terminate(item)
        if candidate is not None:
            pool_state = self._pool_state_for(pool_id)
            pool_state.health_status = "healthy"
            pool_state.consecutive_health_failures = 0
            pool_state.next_restart_at = None
            pool_state.last_error = None
        return candidate, failures

    # ------------------------------------------------------------------
    # 热重载 / 停用
    # ------------------------------------------------------------------

    def reload(self, plugin_id):
        with self._lock_for(plugin_id):
            state = self._state_for(plugin_id)
            try:
                directory, manifest = self._read_manifest(plugin_id)
            except Exception as exc:
                state.last_error = str(exc)
                raise
            mode = self._resolve_worker_mode(plugin_id, directory, manifest)
            with self._processes_lock:
                current_pool = self._plugin_to_pool.get(plugin_id)
            pool_id = current_pool or DEFAULT_POOL_ID
            if mode == "shared":
                others = []
                for pid in self._pool_members(pool_id):
                    if pid == plugin_id:
                        continue
                    view = self.processes.get(pid)
                    others.append((pid, view.manifest if view else {"id": pid}))
                conflict = self._pool_conflict(plugin_id, manifest, others)
                if conflict:
                    logger.warning("插件 %s %s，已自动降级为独享 Worker", plugin_id, conflict)
                    self._append_log(plugin_id, "WARNING", f"{conflict}，已自动降级为独享 Worker")
                    mode = "isolated"
            try:
                if mode == "shared":
                    result = self._reload_shared(plugin_id, pool_id)
                elif current_pool:
                    result = self._reload_out_of_pool(plugin_id, current_pool)
                else:
                    result = self._reload_isolated(plugin_id)
            except Exception as exc:
                state.last_error = str(exc)
                raise
            self._mark_healthy(state)
            self._ensure_watchdog()
            return result

    def _reload_isolated(self, plugin_id):
        candidate = self._spawn(plugin_id)
        with self._processes_lock:
            old = self.processes.get(plugin_id)
        if old is not None and old.pool_id:
            old = None
        deactivated_old = False
        if old and old.process.poll() is None:
            try:
                self._deactivate(old)
                deactivated_old = True
            except Exception as exc:
                logger.warning("停用旧插件 Worker 失败，将继续切换候选实例 (%s): %s", plugin_id, exc)

        try:
            self._activate(candidate)
        except Exception:
            self._terminate(candidate)
            if old and old.process.poll() is None and deactivated_old:
                try:
                    self._reactivate(old)
                except Exception:
                    logger.exception("恢复旧插件 Worker 失败: %s", plugin_id)
            raise

        with self._processes_lock:
            self.processes[plugin_id] = candidate
            self._plugin_modes[plugin_id] = "isolated"
            self._sync_manifests()
        if old:
            self._terminate(old)
        return {"id": plugin_id, "version": candidate.version, "hot_applied": True, "restart_required": False}

    def _reload_shared(self, plugin_id, pool_id):
        """目标插件进入（或留在）共享池：以“在役成员 ∪ 目标”启动候选池，蓝绿切换。"""
        with self._pool_lock:
            members = sorted(set(self._pool_members(pool_id)) | {plugin_id})
            with self._processes_lock:
                old_item = self.processes.get(plugin_id)
            old_isolated = {plugin_id: old_item} if old_item is not None and not old_item.pool_id else {}
            candidate, _ = self._apply_pool_change(pool_id, members, strict=True, old_isolated=old_isolated)
        version = candidate.views[plugin_id].version if candidate and plugin_id in candidate.views else ""
        self._append_log(plugin_id, "INFO", f"插件已在共享池 {pool_id} 中生效")
        return {"id": plugin_id, "version": version, "hot_applied": True, "restart_required": False}

    def _reload_out_of_pool(self, plugin_id, pool_id):
        """目标插件从共享池移出改为独享 Worker（如新增 requirements.txt）：同时重建不含它的共享池。"""
        with self._pool_lock:
            remaining = [pid for pid in self._pool_members(pool_id) if pid != plugin_id]
            candidate_iso = self._spawn(plugin_id)
            self._apply_pool_change(pool_id, remaining, strict=True, new_isolated={plugin_id: candidate_iso})
        self._append_log(plugin_id, "INFO", f"插件已从共享池 {pool_id} 移出，改为独享 Worker")
        return {"id": plugin_id, "version": candidate_iso.version, "hot_applied": True, "restart_required": False}

    def stop(self, plugin_id):
        with self._lock_for(plugin_id):
            state = self._state_for(plugin_id)
            state.desired_running = False
            state.health_status = "stopped"
            state.next_restart_at = None
            state.consecutive_health_failures = 0
            with self._processes_lock:
                pool_id = self._plugin_to_pool.get(plugin_id)
            if pool_id:
                self._stop_pool_member(plugin_id, pool_id)
                return
            self._unload_stopped_pool_member(plugin_id)
            with self._processes_lock:
                item = self.processes.pop(plugin_id, None)
                self._sync_manifests()
            if item:
                self._append_log(plugin_id, "INFO", "Worker 已停止")
                self._terminate(item)

    def _stop_pool_member(self, plugin_id, pool_id):
        """停用共享池内单个插件：立即停用其路由与定时任务；池空则终止，插件目录已删除（卸载）则重建池释放内存。"""
        with self._pool_lock:
            with self._processes_lock:
                pool = self.pools.get(pool_id)
                view = self.processes.get(plugin_id)
                if view is not None and view.pool_id == pool_id:
                    self.processes.pop(plugin_id, None)
                self._plugin_to_pool.pop(plugin_id, None)
                self._sync_manifests()
            if pool is not None and pool.process.poll() is None and plugin_id in pool.views:
                try:
                    self._pool_call(pool, plugin_id, "deactivate", 15)
                except Exception as exc:
                    logger.warning("停用共享池插件失败 (%s): %s", plugin_id, exc)
            if pool is not None:
                # 停用后立即吊销该插件在旧池中的令牌，残留线程无法再访问 Host 数据
                self.ipc_host.revoke_token(pool.ipc_tokens.get(plugin_id))
            self._append_log(plugin_id, "INFO", f"插件已在共享池 {pool_id} 中停用")
            remaining = self._pool_members(pool_id)
            if pool is None:
                return
            if not remaining:
                with self._processes_lock:
                    if self.pools.get(pool_id) is pool:
                        self.pools.pop(pool_id, None)
                    self._pool_states.pop(pool_id, None)
                self._append_pool_log(pool_id, pool.members, "INFO", "共享池已无运行中插件，池进程已终止")
                self._terminate_pool(pool)
                return
            if not (self.store.plugins_dir / plugin_id).is_dir():
                try:
                    self._apply_pool_change(pool_id, remaining, strict=True)
                    self._append_pool_log(pool_id, remaining, "INFO", f"插件 {plugin_id} 已卸载，共享池已重建")
                except Exception as exc:
                    logger.warning("卸载后重建共享池失败，旧池继续服役 (%s): %s", pool_id, exc)

    def _unload_stopped_pool_member(self, plugin_id):
        """已停用但代码仍驻留在共享池中的插件，目录被删除（卸载）后重建池以释放内存。"""
        if (self.store.plugins_dir / plugin_id).is_dir():
            return
        with self._processes_lock:
            pools = [pool for pool in self.pools.values() if plugin_id in pool.plugin_ids]
        for pool in pools:
            with self._pool_lock:
                with self._processes_lock:
                    if self.pools.get(pool.pool_id) is not pool:
                        continue
                remaining = self._pool_members(pool.pool_id)
                if not remaining:
                    with self._processes_lock:
                        self.pools.pop(pool.pool_id, None)
                        self._pool_states.pop(pool.pool_id, None)
                    self._terminate_pool(pool)
                    continue
                try:
                    self._apply_pool_change(pool.pool_id, remaining, strict=True)
                    self._append_pool_log(pool.pool_id, remaining, "INFO", f"插件 {plugin_id} 已卸载，共享池已重建")
                except Exception as exc:
                    logger.warning("卸载后重建共享池失败，旧池继续服役 (%s): %s", pool.pool_id, exc)

    def degrade_pool_to_isolated(self, pool_id: str, reason: str = ""):
        """共享池连续崩溃：把池内全部插件强制降级为独享 Worker，由 Watchdog 逐个拉起并各自独立熔断。"""
        with self._pool_lock:
            members = self._pool_members(pool_id)
            with self._processes_lock:
                pool = self.pools.pop(pool_id, None)
                for pid in members:
                    view = self.processes.get(pid)
                    if view is not None and view.pool_id == pool_id:
                        self.processes.pop(pid, None)
                    self._plugin_to_pool.pop(pid, None)
                    self._plugin_modes[pid] = "isolated"
                self._pool_states.pop(pool_id, None)
                self._sync_manifests()
            self._forced_isolated.update(members)
            if pool is not None:
                self._terminate_pool(pool)
            now = time.monotonic()
            message = f"共享池 {pool_id} 连续崩溃，已降级为独享 Worker 逐个拉起" + (f"：{reason}" if reason else "")
            logger.error(message)
            for pid in members:
                state = self._state_for(pid)
                state.desired_running = True
                state.health_status = "restarting"
                state.next_restart_at = now
                state.failure_times.clear()
                state.consecutive_health_failures = 0
                state.last_error = message
                self._append_log(pid, "ERROR", message)
        self._ensure_watchdog()
        return members

    # ------------------------------------------------------------------
    # 共享池健康检查
    # ------------------------------------------------------------------

    def _check_pool_once(self, pool_id: str):
        if not self._pool_lock.acquire(blocking=False):
            return
        try:
            if self._watchdog_stop.is_set():
                return
            members = self._pool_members(pool_id)
            if not members:
                return
            pool_state = self._pool_state_for(pool_id)
            now = time.monotonic()
            if pool_state.health_status == "restarting":
                if pool_state.next_restart_at is not None and now < pool_state.next_restart_at:
                    return
                pool_state.restart_count += 1
                self._append_pool_log(pool_id, members, "WARNING", f"正在尝试第 {pool_state.restart_count} 次自动重启共享池")
                try:
                    candidate, failures = self._apply_pool_change(
                        pool_id, members, strict=False, stop_event=self._watchdog_stop
                    )
                except Exception as exc:
                    if self._watchdog_stop.is_set():
                        return
                    self._record_pool_failure(pool_id, pool_state, f"共享池自动重启失败: {exc}", time.monotonic())
                    return
                for pid in members:
                    state = self._state_for(pid)
                    if pid in failures:
                        self._mark_crashed(pid, state, failures[pid])
                    else:
                        state.health_status = "healthy"
                        state.restart_count += 1
                        state.last_error = None
                        state.next_restart_at = None
                if candidate is not None:
                    self._append_pool_log(pool_id, members, "INFO", "共享池自动重启成功")
                return

            with self._processes_lock:
                pool = self.pools.get(pool_id)
            if pool is None or pool.process.poll() is not None:
                exit_code = pool.process.returncode if pool else "unknown"
                self._drop_pool(pool_id, pool)
                self._record_pool_failure(pool_id, pool_state, f"共享池进程意外退出 (code={exit_code})", now)
                return
            try:
                with self._client(pool, 3) as client:
                    response = client.get("/__health")
                    response.raise_for_status()
                    plugins = response.json().get("plugins") or {}
                bad = [
                    pid for pid in members
                    if pid in pool.views and not (
                        (plugins.get(pid) or {}).get("status") == "ok" and (plugins.get(pid) or {}).get("active")
                    )
                ]
                if bad:
                    raise RuntimeError(f"池内插件状态异常: {', '.join(bad)}")
                pool_state.consecutive_health_failures = 0
            except Exception as exc:
                pool_state.consecutive_health_failures += 1
                threshold = self._health_fail_threshold()
                if pool_state.consecutive_health_failures >= threshold:
                    self._drop_pool(pool_id, pool)
                    self._record_pool_failure(
                        pool_id, pool_state, f"共享池健康检查连续 {pool_state.consecutive_health_failures} 次失败: {exc}", now
                    )
                else:
                    pool_state.last_error = f"健康检查失败 ({pool_state.consecutive_health_failures}/{threshold}): {exc}"
        finally:
            self._pool_lock.release()

    def _drop_pool(self, pool_id: str, pool: PluginPool | None):
        with self._processes_lock:
            if pool is not None and self.pools.get(pool_id) is pool:
                self.pools.pop(pool_id, None)
            if pool is not None:
                for pid, view in pool.views.items():
                    if self.processes.get(pid) is view:
                        self.processes.pop(pid, None)
            self._sync_manifests()
        if pool is not None:
            self._terminate_pool(pool)

    def _record_pool_failure(self, pool_id: str, pool_state: PoolRuntimeState, reason: str, now: float):
        window = self._circuit_window()
        threshold = self._pool_degrade_threshold()
        pool_state.failure_times = [t for t in pool_state.failure_times if now - t <= window]
        pool_state.failure_times.append(now)
        pool_state.last_error = str(reason)
        pool_state.consecutive_health_failures = 0
        failures = len(pool_state.failure_times)
        members = self._pool_members(pool_id)
        for pid in members:
            state = self._state_for(pid)
            state.last_error = str(reason)
            state.health_status = "restarting"
        if failures >= threshold:
            self.degrade_pool_to_isolated(pool_id, f"{int(window)}s 内崩溃 {failures} 次：{reason}")
            return
        delay = self._backoff_base() * (2 ** (failures - 1))
        pool_state.health_status = "restarting"
        pool_state.next_restart_at = now + delay
        logger.warning("共享池 %s 异常，%.2fs 后重启（%d/%d）：%s", pool_id, delay, failures, threshold, reason)
        self._append_pool_log(
            pool_id, members, "WARNING", f"共享池异常（{failures}/{threshold}），将在 {delay:.2f}s 后重启：{reason}"
        )

    def stop_all(self):
        self._watchdog_stop.set()
        with self._watchdog_guard:
            thread = self._watchdog_thread
            self._watchdog_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        # 先整体终止共享池，避免逐个停用成员时反复重建
        with self._pool_lock:
            with self._processes_lock:
                pools = list(self.pools.values())
                self.pools.clear()
                pooled = list(self._plugin_to_pool)
                self._plugin_to_pool.clear()
                for pool in pools:
                    for pid, view in pool.views.items():
                        if self.processes.get(pid) is view:
                            self.processes.pop(pid, None)
                self._pool_states.clear()
                self._sync_manifests()
            for pid in pooled:
                state = self._state_for(pid)
                state.desired_running = False
                state.health_status = "stopped"
                state.next_restart_at = None
            for pool in pools:
                self._append_pool_log(pool.pool_id, pool.members, "INFO", "共享池 Worker 已停止")
                self._terminate_pool(pool)
        with self._processes_lock:
            plugin_ids = sorted(set(self.processes) | set(self._states))
        for plugin_id in plugin_ids:
            self.stop(plugin_id)
        # 兜底清理残留的池配置文件
        for leftover in self.socket_dir.glob("pool-*.json"):
            leftover.unlink(missing_ok=True)
        self.ipc_host.stop()

    # ------------------------------------------------------------------
    # 查询与代理
    # ------------------------------------------------------------------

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
        # 契约：保持原 5 字段不变；运行模式展示信息见 worker_info()
        return {
            "running": running,
            "version": version,
            "health_status": health_status,
            "restart_count": restart_count,
            "last_error": last_error,
        }

    def worker_info(self, plugin_id):
        """插件运行模式展示信息：worker_mode 为 shared / isolated，pool_id 仅共享池成员非空。"""
        canonical_id, item = self._resolve_canonical_id(plugin_id)
        with self._processes_lock:
            pool_id = item.pool_id if item else self._plugin_to_pool.get(canonical_id)
            worker_mode = "shared" if pool_id else self._plugin_modes.get(canonical_id, DEFAULT_WORKER_MODE)
        return {"worker_mode": worker_mode, "pool_id": pool_id}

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
