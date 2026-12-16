"""插件共享 Worker 池 Supervisor 接入：分流优先级、安全边界、蓝绿热切换、停用卸载、崩溃降级与日志分流。

全部在 tmp_path 下启动真实 Worker 子进程与 UDS IPC，不连接任何生产环境。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import stat
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from notifyhub.auth import AuthService
from notifyhub.plugin_supervisor import DEFAULT_POOL_ID, PluginSupervisor
from notifyhub.store import Store

SECRET_KEYS = ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN")

PLUGIN_SOURCE = '''
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Request

from notifyhub.controller.server import server
from notifyhub.plugins.utils import get_plugin_config

PID = "__PID__"
MID = "__MID__"
VERSION = "__VER__"
logger = logging.getLogger(__name__)

plugin_router = APIRouter(prefix="/" + PID)


@plugin_router.get("/info")
def info():
    return {"pid": os.getpid(), "plugin": PID, "version": VERSION}


@plugin_router.get("/ipc")
def ipc():
    server._store.cache_set("k-" + PID, VERSION)
    return {"cache": server._store.cache_get("k-" + PID), "config": get_plugin_config(MID)}


@plugin_router.get("/cookies")
def cookies(request: Request):
    return {"cookies": dict(request.cookies)}


@plugin_router.get("/log")
def log():
    logger.warning("日志来自 " + PID + " token=topsecret-" + PID)
    return {"ok": True}


@plugin_router.get("/probe")
def probe():
    workdir = Path(os.environ["WORKDIR"])
    return {
        "workdir": str(workdir),
        "has_db": (workdir / "db").exists(),
        "has_config": (workdir / "conf" / "config.json").exists(),
        "leaked": [k for k in ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN",
                               "NOTIFY_PLUGIN_POOL_TOKENS_JSON", "NOTIFY_PLUGIN_IPC_TOKEN") if k in os.environ],
    }
'''

CRASH_SOURCE = '''
import os
import threading
import time

from fastapi import APIRouter

from notifyhub.plugins.common import after_setup

plugin_router = APIRouter(prefix="/__PID__")


@plugin_router.get("/info")
def info():
    return {"pid": os.getpid(), "plugin": "__PID__"}


@after_setup("__MID__", "激活后延迟崩溃")
def _boom():
    def _later():
        time.sleep(0.6)
        os._exit(3)

    threading.Thread(target=_later, daemon=True).start()
'''


def _short_socket_dir(tmp_path):
    digest = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]
    return f"/tmp/nh-pps-{digest}"


def write_plugin(store, plugin_id, *, version="1.0.0", manifest_id=None, extra=None, source=None, requirements=None):
    directory = store.plugins_dir / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {"id": manifest_id or plugin_id, "name": plugin_id, "version": version}
    manifest.update(extra or {})
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    body = source if source is not None else PLUGIN_SOURCE
    body = body.replace("__PID__", plugin_id).replace("__MID__", manifest_id or plugin_id).replace("__VER__", version)
    (directory / "__init__.py").write_text(body, encoding="utf-8")
    if requirements is not None:
        (directory / "requirements.txt").write_text(requirements, encoding="utf-8")
    return directory


def get(item, path, timeout=10):
    transport = httpx.HTTPTransport(uds=str(item.socket))
    with httpx.Client(transport=transport, base_url="http://plugin", timeout=timeout) as client:
        return client.get(path)


def call(supervisor, plugin_id, sub):
    return get(supervisor.processes[plugin_id], f"/api/plugins/{plugin_id}/{sub}")


def wait_for(predicate, timeout=30, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_SOCKET_DIR", _short_socket_dir(tmp_path))
    monkeypatch.setenv("INSTALL_PLUGIN_REQUIREMENTS", "0")
    monkeypatch.delenv("PLUGIN_WORKER_MODE", raising=False)
    for key in SECRET_KEYS:
        monkeypatch.setenv(key, f"top-secret-{key}")
    store = Store(tmp_path)
    supervisors = []

    def make():
        supervisor = PluginSupervisor(store)
        supervisors.append(supervisor)
        return supervisor

    yield store, make
    for supervisor in supervisors:
        supervisor.stop_all()
    shutil.rmtree(_short_socket_dir(tmp_path), ignore_errors=True)


# ---------------------------------------------------------------------------
# 1. 默认模式与分流优先级
# ---------------------------------------------------------------------------


def test_default_mode_is_isolated(env):
    store, make = env
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    supervisor = make()
    supervisor.start_all()
    pa, pb = supervisor.processes["pa"], supervisor.processes["pb"]
    assert pa.pool_id is None and pb.pool_id is None
    assert pa.process.pid != pb.process.pid
    assert supervisor.pools == {}
    assert supervisor.worker_info("pa") == {"worker_mode": "isolated", "pool_id": None}
    assert call(supervisor, "pa", "info").json()["plugin"] == "pa"
    # status() 原 5 字段契约保持不变
    assert set(supervisor.status("pa")) == {"running", "version", "health_status", "restart_count", "last_error"}


def test_shared_mode_routing_priority(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", " Shared ")
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    write_plugin(store, "preq", requirements="requests==2.32.3\n")
    write_plugin(store, "pman", extra={"worker": "isolated"})
    write_plugin(store, "povr", extra={"worker": "isolated"})
    write_plugin(store, "pforce")
    store.save_config(
        {
            **store.config,
            "app": {**store.config.get("app", {}), "plugin_worker_overrides": {"povr": "shared", "pforce": "isolated"}},
        }
    )
    supervisor = make()
    supervisor.start_all()
    procs = supervisor.processes
    pool_pid = procs["pa"].process.pid
    assert procs["pb"].process.pid == pool_pid
    assert procs["povr"].process.pid == pool_pid  # 配置覆盖优先于 manifest 声明
    assert procs["pa"].pool_id == DEFAULT_POOL_ID
    for isolated in ("preq", "pman", "pforce"):
        assert procs[isolated].pool_id is None
        assert procs[isolated].process.pid != pool_pid
    assert supervisor.worker_info("pb") == {"worker_mode": "shared", "pool_id": DEFAULT_POOL_ID}
    assert supervisor.worker_info("preq")["worker_mode"] == "isolated"
    assert sorted(supervisor.pools[DEFAULT_POOL_ID].plugin_ids) == ["pa", "pb", "povr"]
    for plugin_id in procs:
        assert call(supervisor, plugin_id, "info").json()["plugin"] == plugin_id
        assert supervisor.status(plugin_id)["health_status"] == "healthy"


def test_manifest_cannot_escalate_to_shared_and_invalid_mode_falls_back(env, monkeypatch):
    store, make = env
    write_plugin(store, "pesc", extra={"worker": "shared"})
    write_plugin(store, "pother")
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "bogus")
    supervisor = make()
    supervisor.start_all()
    assert supervisor.processes["pesc"].pool_id is None
    assert supervisor.processes["pother"].pool_id is None
    assert supervisor.processes["pesc"].process.pid != supervisor.processes["pother"].process.pid


def test_identifier_conflicts_degrade_later_plugin_to_isolated(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    # 包名冲突：dash-x 与 dash_x 导入包名相同；manifest_id 冲突：pz 声明 id=pdelta
    write_plugin(store, "dash-x")
    write_plugin(store, "dash_x")
    write_plugin(store, "pdelta")
    write_plugin(store, "pz", manifest_id="pdelta")
    supervisor = make()
    supervisor.start_all()
    procs = supervisor.processes
    assert procs["dash-x"].pool_id == DEFAULT_POOL_ID
    assert procs["pdelta"].pool_id == DEFAULT_POOL_ID
    assert procs["dash_x"].pool_id is None
    assert procs["pz"].pool_id is None
    for plugin_id in ("dash-x", "dash_x", "pdelta", "pz"):
        assert call(supervisor, plugin_id, "info").json()["plugin"] == plugin_id
    assert any("降级为独享" in entry["message"] for entry in supervisor.logs("pz"))


# ---------------------------------------------------------------------------
# 2. 安全隔离边界
# ---------------------------------------------------------------------------


def test_pool_security_boundaries(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    write_plugin(store, "pa", extra={"public_paths": ["public/*"]})
    write_plugin(store, "pb")
    store.save_plugin_config("pa", "pa", {"token": "cfg-a"})
    supervisor = make()
    supervisor.start_all()
    pool = supervisor.pools[DEFAULT_POOL_ID]

    probe = call(supervisor, "pa", "probe").json()
    assert probe["leaked"] == []
    assert probe["workdir"] == str(store.data_dir / "plugin-pool-sandbox" / DEFAULT_POOL_ID)
    assert probe["workdir"] != str(store.data_dir)
    assert probe["has_db"] is False and probe["has_config"] is False
    assert call(supervisor, "pa", "ipc").json() == {"cache": "1.0.0", "config": {"token": "cfg-a"}}

    # 池配置文件：0600、无明文令牌；令牌也不出现在命令行
    assert stat.S_IMODE(pool.config_path.stat().st_mode) == 0o600
    content = pool.config_path.read_text(encoding="utf-8")
    assert "ipc_token" not in content
    args = subprocess.run(["ps", "-o", "args=", "-p", str(pool.process.pid)], capture_output=True, text=True).stdout
    for token in pool.ipc_tokens.values():
        assert token not in content
        assert token not in args
    assert len(set(pool.ipc_tokens.values())) == 2

    # 代理剥离 notify_session，manifest_for / public_paths 规则对池内插件生效
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/plugins/pa/cookies",
        "raw_path": b"/api/plugins/pa/cookies",
        "query_string": b"",
        "headers": [(b"cookie", b"notify_session=admin-session; theme=dark"), (b"host", b"router")],
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    response = asyncio.run(supervisor.proxy("pa", "cookies", Request(scope, receive)))
    assert json.loads(response.body) == {"cookies": {"theme": "dark"}}
    assert supervisor.manifest_for("pa")["public_paths"] == ["public/*"]
    assert AuthService.plugin_path_public(supervisor, "pa", "public/x") is True
    assert AuthService.plugin_path_public(supervisor, "pa", "cookies") is False
    assert AuthService.plugin_path_public(supervisor, "pb", "cookies") is False

    config_path, socket = pool.config_path, pool.socket
    supervisor.stop_all()
    assert pool.process.poll() is not None
    assert not config_path.exists()
    assert not socket.exists()
    assert list(supervisor.socket_dir.glob("pool-*.json")) == []


# ---------------------------------------------------------------------------
# 3. 蓝绿热更新与失败回滚
# ---------------------------------------------------------------------------


def test_blue_green_reload_and_failed_upgrade_keeps_old_pool(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    store.save_plugin_config("pb", "pb", {"token": "cfg-b"})
    supervisor = make()
    supervisor.start_all()
    old_pool = supervisor.pools[DEFAULT_POOL_ID]
    old_tokens = dict(old_pool.ipc_tokens)

    write_plugin(store, "pa", version="2.0.0")
    result = supervisor.reload("pa")
    assert result == {"id": "pa", "version": "2.0.0", "hot_applied": True, "restart_required": False}
    new_pool = supervisor.pools[DEFAULT_POOL_ID]
    assert new_pool is not old_pool
    assert old_pool.process.poll() is not None
    assert not old_pool.config_path.exists()
    assert call(supervisor, "pa", "info").json()["version"] == "2.0.0"
    # 同池插件 B 切换后 IPC 读写正常：旧令牌按值吊销，新令牌未被误撤
    assert call(supervisor, "pb", "ipc").json() == {"cache": "1.0.0", "config": {"token": "cfg-b"}}
    for token in old_tokens.values():
        assert supervisor.ipc_host.resolve_token(token) is None
    assert supervisor.ipc_host.resolve_token(new_pool.ipc_tokens["pb"]).plugin_id == "pb"
    assert supervisor.processes["pa"].process.pid == supervisor.processes["pb"].process.pid

    # 坏版本升级：候选池中目标插件加载失败 -> 抛错，旧池继续服役
    write_plugin(store, "pa", version="3.0.0", source="this is not valid python !!!\n")
    with pytest.raises(RuntimeError, match="pa"):
        supervisor.reload("pa")
    assert supervisor.pools[DEFAULT_POOL_ID] is new_pool
    assert new_pool.process.poll() is None
    assert call(supervisor, "pa", "info").json()["version"] == "2.0.0"
    assert call(supervisor, "pb", "ipc").status_code == 200
    health = get(new_pool, "/__health").json()["plugins"]
    assert health["pa"]["active"] is True and health["pb"]["active"] is True
    assert list(supervisor.socket_dir.glob("pool-*.json")) == [new_pool.config_path]


def test_reload_moves_plugin_out_of_pool_when_requirements_added(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    supervisor = make()
    supervisor.start_all()
    pool_pid = supervisor.processes["pb"].process.pid
    write_plugin(store, "pa", version="1.1.0", requirements="httpx\n")
    supervisor.reload("pa")
    assert supervisor.processes["pa"].pool_id is None
    assert supervisor.processes["pa"].process.pid != supervisor.processes["pb"].process.pid
    assert supervisor.processes["pb"].process.pid != pool_pid  # 旧池已重建为不含 pa 的新池
    assert supervisor.pools[DEFAULT_POOL_ID].plugin_ids == ["pb"]
    assert call(supervisor, "pa", "info").json()["version"] == "1.1.0"
    assert call(supervisor, "pb", "ipc").status_code == 200

    # 再移回共享池（删除依赖），独享 Worker 被替换
    isolated_proc = supervisor.processes["pa"].process
    (store.plugins_dir / "pa" / "requirements.txt").unlink()
    supervisor.reload("pa")
    assert supervisor.processes["pa"].pool_id == DEFAULT_POOL_ID
    assert isolated_proc.poll() is not None
    assert call(supervisor, "pa", "info").status_code == 200


# ---------------------------------------------------------------------------
# 4. 单插件停用与卸载重建
# ---------------------------------------------------------------------------


def test_stop_single_pool_member_and_uninstall_rebuild(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    supervisor = make()
    supervisor.start_all()
    pool = supervisor.pools[DEFAULT_POOL_ID]
    pa_token = pool.ipc_tokens["pa"]

    supervisor.stop("pa")
    assert supervisor.status("pa")["health_status"] == "stopped"
    assert supervisor.status("pa")["running"] is False
    assert get(pool, "/api/plugins/pa/info").status_code == 503
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(supervisor.proxy("pa", "info", None))
    assert exc_info.value.status_code == 503
    assert supervisor.ipc_host.resolve_token(pa_token) is None
    assert call(supervisor, "pb", "info").status_code == 200
    assert supervisor.pools[DEFAULT_POOL_ID] is pool  # 目录仍在：仅停用不重建

    # 卸载：目录删除后再 stop -> 重建不含 pa 的新池释放内存
    shutil.rmtree(store.plugins_dir / "pa")
    supervisor.stop("pa")
    rebuilt = supervisor.pools[DEFAULT_POOL_ID]
    assert rebuilt is not pool
    assert rebuilt.members == ["pb"]
    assert pool.process.poll() is not None
    assert call(supervisor, "pb", "ipc").status_code == 200

    # 池内最后一个插件停用 -> 池进程终止
    supervisor.stop("pb")
    assert supervisor.pools == {}
    assert rebuilt.process.poll() is not None


def test_uninstall_running_pool_member_rebuilds_pool(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    supervisor = make()
    supervisor.start_all()
    pool = supervisor.pools[DEFAULT_POOL_ID]
    shutil.rmtree(store.plugins_dir / "pa")
    supervisor.stop("pa")  # 与 routers/plugins.py 卸载流程一致：先删目录再 stop
    assert supervisor.pools[DEFAULT_POOL_ID].members == ["pb"]
    assert pool.process.poll() is not None
    assert "pa" not in supervisor.processes
    assert call(supervisor, "pb", "info").status_code == 200


# ---------------------------------------------------------------------------
# 5. 共享池连续崩溃自动拆回独享
# ---------------------------------------------------------------------------


def test_pool_crash_loop_degrades_to_isolated_workers(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    monkeypatch.setenv("PLUGIN_WATCHDOG_INTERVAL", "0.05")
    monkeypatch.setenv("PLUGIN_RESTART_BACKOFF_BASE", "0.05")
    monkeypatch.setenv("PLUGIN_CIRCUIT_WINDOW", "120")
    monkeypatch.setenv("PLUGIN_CIRCUIT_MAX_FAILURES", "3")
    monkeypatch.setenv("PLUGIN_POOL_DEGRADE_AFTER", "2")
    write_plugin(store, "pbad", source=CRASH_SOURCE)
    write_plugin(store, "pgood")
    supervisor = make()
    supervisor.start_all()
    assert supervisor.processes["pgood"].pool_id == DEFAULT_POOL_ID

    def degraded():
        item = supervisor.processes.get("pgood")
        return (
            item is not None
            and item.pool_id is None
            and item.process.poll() is None
            and supervisor.status("pgood")["health_status"] == "healthy"
            and supervisor.status("pbad")["health_status"] == "crashed"
        )

    assert wait_for(degraded, timeout=90), (supervisor.status("pgood"), supervisor.status("pbad"))
    assert supervisor.pools == {}
    assert supervisor.worker_info("pgood") == {"worker_mode": "isolated", "pool_id": None}
    assert call(supervisor, "pgood", "ipc").status_code == 200
    bad = supervisor.status("pbad")
    assert bad["running"] is False and bad["last_error"]
    assert any("降级为独享" in entry["message"] for entry in supervisor.logs("pgood"))
    assert any("熔断" in entry["message"] for entry in supervisor.logs("pbad"))
    # 正常插件在独享模式下持续健康
    time.sleep(1.0)
    assert supervisor.status("pgood")["health_status"] == "healthy"


# ---------------------------------------------------------------------------
# 6. 日志前缀分流
# ---------------------------------------------------------------------------


def test_pool_logs_split_by_plugin_prefix_and_redacted(env, monkeypatch):
    store, make = env
    monkeypatch.setenv("PLUGIN_WORKER_MODE", "shared")
    write_plugin(store, "pa")
    write_plugin(store, "pb")
    supervisor = make()
    supervisor.start_all()
    assert call(supervisor, "pa", "log").status_code == 200
    assert call(supervisor, "pb", "log").status_code == 200

    def messages(plugin_id):
        return [entry["message"] for entry in supervisor.logs(plugin_id, 500)]

    assert wait_for(lambda: any("日志来自 pa" in m for m in messages("pa")) and any("日志来自 pb" in m for m in messages("pb")))
    pa_logs, pb_logs = messages("pa"), messages("pb")
    assert not any("日志来自 pb" in m for m in pa_logs)
    assert not any("日志来自 pa" in m for m in pb_logs)
    assert not any("topsecret" in m for m in pa_logs + pb_logs)
    assert any("token=••••••" in m for m in pa_logs)
    assert not any("[plugin:" in m for m in pa_logs if "日志来自" in m)
    # 无前缀的公共行（uvicorn 生命周期等）以 [shared] 同步到各成员
    assert any(m.startswith("[shared]") for m in pa_logs)
    assert any(m.startswith("[shared]") for m in pb_logs)
    assert supervisor.pool_logs[DEFAULT_POOL_ID]


def test_isolated_paths_unaffected_by_pool_reload(env, monkeypatch):
    """全局 isolated 下 reload 走原独享路径，返回值契约与旧版一致。"""
    store, make = env
    write_plugin(store, "pa")
    supervisor = make()
    assert supervisor.reload("pa") == {"id": "pa", "version": "1.0.0", "hot_applied": True, "restart_required": False}
    assert supervisor.processes["pa"].pool_id is None
    assert Path(supervisor.processes["pa"].socket).exists()
