import concurrent.futures
import hashlib
import inspect
import json
import time

import httpx
import pytest

from notifyhub import plugin_supervisor as supervisor_module
from notifyhub.plugin_supervisor import PluginSupervisor, _friendly_worker_log
from notifyhub.store import Store


def _short_socket_dir(tmp_path):
    digest = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]
    return f"/tmp/nh-sup-test-{digest}"


def write_plugin(directory, version, body=None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(
        json.dumps({"id": "demo", "name": "Demo", "version": version}),
        encoding="utf-8",
    )
    (directory / "__init__.py").write_text(
        body
        or (
            "from fastapi import APIRouter\n"
            "demo_router = APIRouter(prefix='/demo')\n"
            "@demo_router.get('/version')\n"
            f"def version(): return {{'version': '{version}'}}\n"
        ),
        encoding="utf-8",
    )


def test_worker_migrates_legacy_state_without_preserve_manifest(tmp_path):
    from notifyhub.plugin_worker import create_worker

    store = Store(tmp_path)
    directory = store.plugins_dir / "demo"
    write_plugin(directory, "1.0.0")
    (directory / "state.json").write_text('{"cursor":42}')
    create_worker(directory, tmp_path)
    migrated = tmp_path / "plugin-data" / "demo" / "state.json"
    assert json.loads(migrated.read_text()) == {"cursor": 42}


def worker_version(item):
    transport = httpx.HTTPTransport(uds=str(item.socket))
    with httpx.Client(transport=transport, base_url="http://plugin") as client:
        return client.get("/api/plugins/demo/version").json()["version"]


def worker_health(item):
    transport = httpx.HTTPTransport(uds=str(item.socket))
    with httpx.Client(transport=transport, base_url="http://plugin") as client:
        return client.get("/__health").json()


def test_friendly_worker_log_translates_uvicorn_lifecycle_lines():
    assert _friendly_worker_log("INFO:     Started server process [123]") == "Worker 进程已启动（PID 123）"
    assert _friendly_worker_log("INFO:     Application startup complete.") == "插件启动完成"
    assert _friendly_worker_log("INFO:     Uvicorn running on unix socket /tmp/demo.sock (Press CTRL+C to quit)") == "Worker 正在监听 Unix Socket：/tmp/demo.sock"


def test_supervisor_does_not_use_sigstop_or_sigcont():
    source = inspect.getsource(supervisor_module)
    assert "SIGSTOP" not in source
    assert "SIGCONT" not in source


def test_hot_reload_switches_only_plugin_worker_and_keeps_old_on_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_SOCKET_DIR", _short_socket_dir(tmp_path))
    store = Store(tmp_path)
    directory = store.plugins_dir / "demo"
    write_plugin(directory, "1.0.0")
    supervisor = PluginSupervisor(store)
    try:
        first = supervisor.reload("demo")
        first_process = supervisor.processes["demo"].process
        assert first == {"id": "demo", "version": "1.0.0", "hot_applied": True, "restart_required": False}
        assert worker_version(supervisor.processes["demo"]) == "1.0.0"

        write_plugin(directory, "1.1.0")
        supervisor.reload("demo")
        second = supervisor.processes["demo"]
        assert second.process.pid != first_process.pid
        assert worker_version(second) == "1.1.0"

        write_plugin(directory, "1.2.0", "this is not valid python !!!\n")
        with pytest.raises(RuntimeError, match="exited during startup"):
            supervisor.reload("demo")
        assert second.process.poll() is None
        assert worker_version(second) == "1.1.0"
    finally:
        supervisor.stop_all()


def test_reload_activate_failure_reactivates_old_worker_and_scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_SOCKET_DIR", _short_socket_dir(tmp_path))
    store = Store(tmp_path)
    directory = store.plugins_dir / "demo"
    write_plugin(
        directory,
        "1.0.0",
        "from fastapi import APIRouter\n"
        "from apscheduler.schedulers.base import STATE_RUNNING\n"
        "from notifyhub.controller.schedule import _scheduler\n"
        "demo_router = APIRouter(prefix='/demo')\n"
        "@demo_router.get('/version')\n"
        "def version(): return {'version': '1.0.0', 'scheduler_running': _scheduler.state == STATE_RUNNING}\n",
    )
    supervisor = PluginSupervisor(store)
    try:
        supervisor.reload("demo")
        old_item = supervisor.processes["demo"]
        assert worker_health(old_item)["active"] is True

        # 模拟新版本启动成功但 /__activate 阶段失败
        write_plugin(directory, "2.0.0")
        original_activate = supervisor._activate

        def fail_activate(item):
            if item.version == "2.0.0":
                raise RuntimeError("simulated activate failure")
            return original_activate(item)

        monkeypatch.setattr(supervisor, "_activate", fail_activate)
        with pytest.raises(RuntimeError, match="simulated activate failure"):
            supervisor.reload("demo")

        assert supervisor.processes["demo"] is old_item
        assert old_item.process.poll() is None
        assert worker_health(old_item)["active"] is True
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(old_item.socket)), base_url="http://plugin") as client:
            info = client.get("/api/plugins/demo/version").json()
        assert info == {"version": "1.0.0", "scheduler_running": True}
    finally:
        supervisor.stop_all()


def test_concurrent_reload_and_stop_same_plugin_is_thread_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_SOCKET_DIR", _short_socket_dir(tmp_path))
    store = Store(tmp_path)
    directory = store.plugins_dir / "demo"
    write_plugin(directory, "1.0.0")
    supervisor = PluginSupervisor(store)
    try:
        supervisor.reload("demo")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(supervisor.reload, "demo"),
                pool.submit(supervisor.reload, "demo"),
                pool.submit(supervisor.stop, "demo"),
                pool.submit(supervisor.reload, "demo"),
            ]
            for fut in futures:
                fut.result()
        status = supervisor.status("demo")
        assert status["health_status"] in {"healthy", "stopped"}
        if status["running"]:
            assert supervisor.processes["demo"].process.poll() is None
    finally:
        supervisor.stop_all()


def test_watchdog_auto_restart_and_circuit_breaker_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_SOCKET_DIR", _short_socket_dir(tmp_path))
    monkeypatch.setenv("PLUGIN_WATCHDOG_INTERVAL", "0.05")
    monkeypatch.setenv("PLUGIN_RESTART_BACKOFF_BASE", "0.05")
    monkeypatch.setenv("PLUGIN_CIRCUIT_WINDOW", "60")
    monkeypatch.setenv("PLUGIN_CIRCUIT_MAX_FAILURES", "3")

    store = Store(tmp_path)
    directory = store.plugins_dir / "demo"
    write_plugin(directory, "1.0.0")
    supervisor = PluginSupervisor(store)
    try:
        supervisor.reload("demo")
        first_pid = supervisor.processes["demo"].process.pid

        # 第 1 次崩溃 -> Watchdog 自动拉起新进程
        supervisor.processes["demo"].process.kill()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            st = supervisor.status("demo")
            item = supervisor.processes.get("demo")
            if st["running"] and item and item.process.pid != first_pid:
                break
            time.sleep(0.05)
        st = supervisor.status("demo")
        assert st["running"] is True
        assert st["health_status"] == "healthy"
        assert st["restart_count"] == 1

        # 破坏插件代码并触发后续失败直至熔断（3 次失败阈值）
        write_plugin(directory, "1.0.1", "invalid syntax !!!\n")
        supervisor.processes["demo"].process.kill()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            st = supervisor.status("demo")
            if st["health_status"] == "crashed":
                break
            time.sleep(0.05)
        st = supervisor.status("demo")
        assert st["running"] is False
        assert st["health_status"] == "crashed"
        assert st["last_error"]

        # 修复插件并人工 reload -> 熔断重置为 healthy
        write_plugin(directory, "1.0.2")
        supervisor.reload("demo")
        recovered = supervisor.status("demo")
        assert recovered["running"] is True
        assert recovered["version"] == "1.0.2"
        assert recovered["health_status"] == "healthy"
        assert recovered["restart_count"] == 0
        assert recovered["last_error"] is None
    finally:
        supervisor.stop_all()
