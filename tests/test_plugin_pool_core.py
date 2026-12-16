"""插件共享 Worker 池核心运行时测试：多插件同池隔离、上下文识别、失败隔离与日志前缀。

全部使用 tmp_path 临时数据目录与真实 PluginIPCHost UDS，不接触任何生产环境。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import stat
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from notifyhub.controller import schedule
from notifyhub.controller.server import Server, server
from notifyhub.plugin_ipc import PluginIPCHost
from notifyhub.plugin_pool_context import (
    PluginLogPrefixFilter,
    PoolIPCRouter,
    bind_plugin_context,
    current_plugin_id,
)
from notifyhub.plugin_worker import create_pool_worker
from notifyhub.plugins import common as plugin_common
from notifyhub.store import Store


SECRET_KEYS = ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN")

PLUGIN_SOURCE = '''
import logging
import os
import threading
from pathlib import Path

from fastapi import APIRouter

from notifyhub.controller.schedule import register_cron_job
from notifyhub.controller.server import server
from notifyhub.plugin_pool_context import current_plugin_id
from notifyhub.plugins.common import after_setup
from notifyhub.plugins.sdk import record_event, record_monitor
from notifyhub.plugins.utils import get_plugin_config

PID = "__PID__"
MID = "__MID__"
SETUP_CALLS = []
logger = logging.getLogger(__name__)

__ROUTER__ = APIRouter(prefix="/" + MID)


def _tick():
    server._store.cache_set("tick", PID)
    server.send_notify_by_router("r1", PID + " 定时", "cron")


@after_setup(MID, "注册定时任务")
def _setup():
    SETUP_CALLS.append(PID)
    register_cron_job("*/5 * * * *", PID + " 定时任务", _tick)
    server._store.cache_set("setup", PID)


@__ROUTER__.get("/probe")
def probe():
    workdir = Path(os.environ["WORKDIR"])
    (workdir / "conf" / PID).mkdir(parents=True, exist_ok=True)
    (workdir / "conf" / PID / "note.txt").write_text(PID, encoding="utf-8")
    (workdir / "plugin-data" / PID / "data.txt").write_text(PID, encoding="utf-8")
    server._store.cache_set("http", PID)
    outbox_id = server.send_notify_by_router("r1", PID + " 请求", "http")
    record_monitor("svc", PID + " 服务", "healthy")
    event_id = record_event("sync", "svc", PID + " 事件")
    return {
        "pid": PID,
        "config": get_plugin_config(MID),
        "cache": server._store.cache_get("http"),
        "outbox_id": outbox_id,
        "event_id": event_id,
        "setup_calls": list(SETUP_CALLS),
        "workdir": os.environ.get("WORKDIR"),
        "env_plugin_id": os.environ.get("PLUGIN_ID"),
        "env_plugin_data_dir": os.environ.get("PLUGIN_DATA_DIR"),
        "pool_tokens_env": os.environ.get("NOTIFY_PLUGIN_POOL_TOKENS_JSON"),
        "leaked": [k for k in ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN") if k in os.environ],
    }


def _thread_worker(out):
    try:
        out["ctx_in_thread"] = current_plugin_id.get()
        out["routes"] = [item["route_id"] for item in server._store.routes]
        out["outbox_id"] = server.send_notify_by_router("r1", PID + " 线程", "thread")
        server._store.cache_set("thread", PID)
    except Exception as exc:
        out["error"] = repr(exc)


@__ROUTER__.get("/thread")
def thread_probe():
    out = {}
    worker = threading.Thread(target=_thread_worker, args=(out,))
    worker.start()
    worker.join(10)
    return out


@__ROUTER__.get("/log")
def log_probe():
    logger.info("插件日志 %s", PID)
    logging.getLogger("thirdparty.lib").info("三方库日志 %s", PID)
    return {"ok": True}
'''


def _short_socket_dir(tmp_path):
    digest = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]
    return Path(f"/tmp/nh-pool-test-{digest}")


def _write_plugin(root: Path, plugin_id: str, manifest_id: str, *, source: str | None = None) -> Path:
    plugin_dir = root / "plugins" / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "manifest.json").write_text(
        json.dumps({"id": manifest_id, "name": manifest_id, "version": "1.2.3"}),
        encoding="utf-8",
    )
    body = source if source is not None else (
        PLUGIN_SOURCE.replace("__PID__", plugin_id)
        .replace("__MID__", manifest_id)
        .replace("__ROUTER__", f"{plugin_id}_router")
    )
    (plugin_dir / "__init__.py").write_text(body, encoding="utf-8")
    return plugin_dir


def _seed_store(tmp_path) -> Store:
    store = Store(tmp_path)
    store.save_config(
        {
            "app": {"app_name": "Notify", "site_url": "https://site.example.invalid"},
            "channels": [
                {
                    "name": "hook_main",
                    "type": "webhook",
                    "enabled": True,
                    "config": {"webhook_url": "http://127.0.0.1:9/secret"},
                }
            ],
            "routes": [
                {"route_id": "r1", "route_name": "默认路由", "channel_name": ["hook_main"], "active": True}
            ],
        }
    )
    return store


def _spec(tmp_path, plugin_id, plugin_dir, token=None):
    item = {
        "plugin_id": plugin_id,
        "plugin_dir": str(plugin_dir),
        "plugin_data_dir": str(tmp_path / "plugin-data" / plugin_id),
        "sandbox_dir": str(tmp_path / "plugin-sandbox" / plugin_id),
        "runtime_dir": str(tmp_path / "plugin-runtime" / plugin_id / "python"),
    }
    if token is not None:
        item["ipc_token"] = token
    return item


@pytest.fixture
def pool_env(tmp_path, monkeypatch):
    """隔离进程级全局状态（环境变量、调度器任务、钩子、Server、sys.modules）。"""
    monkeypatch.setenv("INSTALL_PLUGIN_REQUIREMENTS", "0")
    monkeypatch.setenv("WORKDIR", str(tmp_path / "should-be-replaced"))
    monkeypatch.setenv("PLUGIN_ID", "bogus_single_plugin")
    monkeypatch.setenv("PLUGIN_DATA_DIR", str(tmp_path / "bogus-data"))
    monkeypatch.setenv("NOTIFY_PLUGIN_POOL_TOKENS_JSON", "{}")
    for key in SECRET_KEYS:
        monkeypatch.delenv(key, raising=False)
    hooks_before = len(plugin_common._after_setup_hooks)
    owners_before = len(plugin_common._after_setup_owners)
    modules_before = set(sys.modules)
    sock_dir = _short_socket_dir(tmp_path)
    shutil.rmtree(sock_dir, ignore_errors=True)
    host_store = _seed_store(tmp_path)
    host = PluginIPCHost(host_store, sock_dir / "ipc.sock")
    host.ensure_started()
    state = {"plugin_ids": []}
    try:
        yield tmp_path, host_store, host, state
    finally:
        for plugin_id in state["plugin_ids"]:
            schedule.remove_plugin_jobs(plugin_id)
        schedule.stop_scheduler()
        del plugin_common._after_setup_hooks[hooks_before:]
        del plugin_common._after_setup_owners[owners_before:]
        for name in set(sys.modules) - modules_before:
            if name.startswith("_notifyhub_plugin_"):
                sys.modules.pop(name, None)
        Server.configure(None)
        host.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


def _cache_rows(store: Store):
    with store.connect() as db:
        return {
            row["key"]: (row["namespace"], json.loads(row["value"]))
            for row in db.execute('SELECT namespace, "key", value FROM cache WHERE namespace LIKE ?', ("plugin:%",))
        }


def _job(job_id):
    return schedule._scheduler.get_job(job_id)


def test_two_plugins_share_pool_without_crosstalk(pool_env, monkeypatch):
    tmp_path, store, host, state = pool_env
    alpha_dir = _write_plugin(tmp_path, "poolalpha", "poolalpha")
    # beta 目录名与 manifest id 不同，覆盖别名归一化
    beta_dir = _write_plugin(tmp_path, "poolbeta_dir", "poolbeta")
    state["plugin_ids"] += ["poolalpha", "poolbeta_dir"]
    store.save_plugin_config("poolalpha", "Alpha", {"token": "alpha-cfg"})
    store.save_plugin_config("poolbeta", "Beta", {"token": "beta-cfg"})

    alpha_token = host.issue_token("poolalpha", "poolalpha")
    beta_token = host.issue_token("poolbeta_dir", "poolbeta")
    # beta 令牌走环境变量注入，验证读取后被立即清理
    monkeypatch.setenv("NOTIFY_PLUGIN_POOL_TOKENS_JSON", json.dumps({"poolbeta_dir": beta_token}))

    pool_sandbox = tmp_path / "plugin-pool" / "pool-a"
    app = create_pool_worker(
        "pool-a",
        [
            _spec(tmp_path, "poolalpha", alpha_dir, alpha_token),
            _spec(tmp_path, "poolbeta_dir", beta_dir),
        ],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(pool_sandbox),
    )
    assert "NOTIFY_PLUGIN_POOL_TOKENS_JSON" not in os.environ
    assert "PLUGIN_ID" not in os.environ and "PLUGIN_DATA_DIR" not in os.environ
    assert os.environ["WORKDIR"] == str(pool_sandbox)
    assert stat.S_IMODE(pool_sandbox.stat().st_mode) == 0o700

    alpha_mod = sys.modules["_notifyhub_plugin_poolalpha"]
    beta_mod = sys.modules["_notifyhub_plugin_poolbeta_dir"]

    with TestClient(app) as client:
        health = client.get("/__health").json()
        assert health["mode"] == "pool" and health["pool_id"] == "pool-a"
        assert health["plugins"]["poolalpha"]["status"] == "ok"
        assert health["plugins"]["poolbeta_dir"]["id"] == "poolbeta"
        assert health["failed"] == {}

        # 未激活前插件路由一律 503
        assert client.get("/api/plugins/poolalpha/probe").status_code == 503

        # 激活 A 不触发 B 的 after_setup，且 prune 只携带 A 的任务 ID（否则 Host 返回 403）
        assert client.post("/__plugins/poolalpha/activate").status_code == 200
        assert alpha_mod.SETUP_CALLS == ["poolalpha"]
        assert beta_mod.SETUP_CALLS == []
        assert schedule.registered_task_ids("poolalpha") == ["poolalpha:_tick"]
        assert schedule.registered_task_ids("poolbeta_dir") == []

        # 通过 manifest_id 别名激活 B
        assert client.post("/__plugins/poolbeta/activate").status_code == 200
        assert beta_mod.SETUP_CALLS == ["poolbeta_dir"]
        assert alpha_mod.SETUP_CALLS == ["poolalpha"]
        assert {"poolalpha:_tick", "poolbeta_dir:_tick"} <= set(schedule.registered_task_ids())

        tasks = {item["task_id"]: item["plugin_id"] for item in store.list_tasks()}
        assert tasks == {"poolalpha:_tick": "poolalpha", "poolbeta_dir:_tick": "poolbeta_dir"}

        alpha = client.get("/api/plugins/poolalpha/probe")
        beta = client.get("/api/plugins/poolbeta/probe")
        assert alpha.status_code == 200, alpha.text
        assert beta.status_code == 200, beta.text
        alpha, beta = alpha.json(), beta.json()
        assert alpha["config"] == {"token": "alpha-cfg"}
        assert beta["config"] == {"token": "beta-cfg"}
        assert alpha["cache"] == "poolalpha" and beta["cache"] == "poolbeta_dir"
        assert alpha["outbox_id"] and beta["outbox_id"]
        assert alpha["workdir"] == beta["workdir"] == str(pool_sandbox)
        for data in (alpha, beta):
            assert data["env_plugin_id"] is None
            assert data["env_plugin_data_dir"] is None
            assert data["pool_tokens_env"] is None
            assert data["leaked"] == []

        # 文件写入落到各自的单插件沙箱与 plugin-data，且不暴露主控 db/config.json
        assert (tmp_path / "plugin-sandbox" / "poolalpha" / "conf" / "poolalpha" / "note.txt").read_text() == "poolalpha"
        assert (tmp_path / "plugin-sandbox" / "poolbeta_dir" / "conf" / "poolbeta_dir" / "note.txt").read_text() == "poolbeta_dir"
        assert (tmp_path / "plugin-data" / "poolalpha" / "data.txt").read_text() == "poolalpha"
        assert (tmp_path / "plugin-data" / "poolbeta_dir" / "data.txt").read_text() == "poolbeta_dir"
        assert (pool_sandbox / "conf" / "poolbeta").is_symlink()
        assert (pool_sandbox / "plugin-data" / "poolbeta").resolve() == (tmp_path / "plugin-data" / "poolbeta_dir").resolve()
        exposed = {path.name for path in pool_sandbox.iterdir()}
        assert exposed == {"conf", "plugin-data"}
        assert not (pool_sandbox / "db").exists() and not (pool_sandbox / "conf" / "config.json").exists()

        # 监控与事件归属到真实插件（修正旧 SDK 的 plugin: 占位前缀）
        monitors = {item["entity_key"]: item["provider"] for item in store.list_monitors()}
        assert monitors == {"poolalpha:svc": "poolalpha", "poolbeta_dir:svc": "poolbeta_dir"}
        sources = sorted(item["source"] for item in store.list_events("plugin"))
        assert sources == ["poolalpha", "poolbeta_dir"]

        # cron 任务在调度线程（无上下文）中执行时使用各自令牌；兼容旧的 2 参调用
        alpha_job = _job("poolalpha:_tick")
        beta_job = _job("poolbeta_dir:_tick")
        runner = threading.Thread(target=alpha_job.func, args=alpha_job.args, kwargs=alpha_job.kwargs)
        runner.start()
        runner.join(10)
        legacy_runner = threading.Thread(target=schedule._run, args=beta_job.args)
        legacy_runner.start()
        legacy_runner.join(10)
        runs = {item["task_id"]: item["status"] for item in store.list_task_runs()}
        assert runs == {"poolalpha:_tick": "success", "poolbeta_dir:_tick": "success"}

        # Host 侧缓存命名空间互不串扰
        rows = _cache_rows(store)
        for key in ("setup", "http", "tick"):
            assert rows[f"plugin:poolalpha:{key}"] == ("plugin:poolalpha", "poolalpha")
            assert rows[f"plugin:poolbeta_dir:{key}"] == ("plugin:poolbeta_dir", "poolbeta_dir")

        # 停用 A：A 路由 503、任务暂停；B 不受影响
        assert client.post("/__plugins/poolalpha/deactivate").json()["active"] is False
        assert client.get("/api/plugins/poolalpha/probe").status_code == 503
        assert client.get("/api/plugins/poolalpha/probe").json() == {"detail": "plugin deactivated"}
        assert _job("poolalpha:_tick").next_run_time is None
        assert _job("poolbeta_dir:_tick").next_run_time is not None
        assert client.get("/api/plugins/poolbeta/probe").status_code == 200
        assert client.get("/__plugins/poolalpha/health").json()["active"] is False

        # 重新激活 A：恢复 200 与调度，不重复执行 after_setup
        assert client.post("/__plugins/poolalpha/reactivate").status_code == 200
        assert client.get("/api/plugins/poolalpha/probe").status_code == 200
        assert _job("poolalpha:_tick").next_run_time is not None
        assert alpha_mod.SETUP_CALLS == ["poolalpha"]

        assert client.get("/__plugins/unknown/health").status_code == 404

    # 投递记录全部写入 Host 持久化 outbox
    with store.connect() as db:
        titles = sorted(row["title"] for row in db.execute("SELECT title FROM outbox"))
    assert titles.count("poolalpha 请求") == 2
    assert "poolalpha 定时" in titles and "poolbeta_dir 定时" in titles


def test_context_identity_and_thread_stack_fallback(pool_env):
    tmp_path, store, host, state = pool_env
    alpha_dir = _write_plugin(tmp_path, "poolctxa", "poolctxa")
    beta_dir = _write_plugin(tmp_path, "poolctxb", "poolctxb")
    state["plugin_ids"] += ["poolctxa", "poolctxb"]
    store.save_plugin_config("poolctxa", "A", {"token": "a"})
    store.save_plugin_config("poolctxb", "B", {"token": "b"})
    app = create_pool_worker(
        "pool-ctx",
        [
            _spec(tmp_path, "poolctxa", alpha_dir, host.issue_token("poolctxa")),
            _spec(tmp_path, "poolctxb", beta_dir, host.issue_token("poolctxb")),
        ],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(tmp_path / "plugin-pool" / "pool-ctx"),
    )
    router = app.state.pool_router
    with TestClient(app) as client:
        for pid in ("poolctxa", "poolctxb"):
            assert client.post(f"/__plugins/{pid}/activate").status_code == 200
        for pid in ("poolctxa", "poolctxb"):
            data = client.get(f"/api/plugins/{pid}/thread").json()
            # 原生线程不继承 ContextVar，必须靠调用栈包名识别来源插件
            assert data.get("error") is None, data
            assert data["ctx_in_thread"] is None
            assert data["routes"] == ["r1"]
            assert data["outbox_id"]
        rows = _cache_rows(store)
        assert rows["plugin:poolctxa:thread"] == ("plugin:poolctxa", "poolctxa")
        assert rows["plugin:poolctxb:thread"] == ("plugin:poolctxb", "poolctxb")

    # 脱离插件上下文且调用栈无插件帧：明确拒绝，不回退到任意插件
    with pytest.raises(RuntimeError, match="无法识别当前插件上下文"):
        router.routes
    with pytest.raises(RuntimeError, match="无法识别当前插件上下文"):
        router.enqueue_router("r1", "t", "c")
    with pytest.raises(RuntimeError):
        router.cache_set("x", 1)

    # 绑定了不属于本池的上下文同样拒绝
    with bind_plugin_context("not_in_pool"):
        with pytest.raises(RuntimeError):
            router.channels

    # 显式 plugin_id：不在池中、或与当前调用来源不一致时拒绝（禁止跨插件读配置）
    with pytest.raises(PermissionError):
        router.get_plugin_config("someone_else")
    with bind_plugin_context("poolctxa"):
        assert router.get_plugin_config("poolctxa") == {"token": "a"}
        with pytest.raises(PermissionError):
            router.get_plugin_config("poolctxb")
        with pytest.raises(PermissionError):
            router.start_task_run("poolctxb:_tick")
    # 无上下文时显式 plugin_id 可用（与单插件 IPC 语义一致）
    assert router.get_plugin_config("poolctxb") == {"token": "b"}
    with bind_plugin_context("poolctxb"):
        assert [item["route_id"] for item in router.routes] == ["r1"]
        assert server.site_url == "https://site.example.invalid"


def test_pool_router_unit_close_isolates_errors():
    closed = []

    class _Client:
        def __init__(self, pid, fail=False):
            self.plugin_id = pid
            self.fail = fail

        def close(self):
            closed.append(self.plugin_id)
            if self.fail:
                raise OSError("boom")

    router = PoolIPCRouter({"a": _Client("a", fail=True), "b": _Client("b")}, {"a_m": "a"})
    router.close()
    assert closed == ["a", "b"]
    assert router.canonical_id("a_m") == "a"
    assert router.canonical_id("zzz") is None


def test_failed_plugin_does_not_break_pool(pool_env):
    tmp_path, store, host, state = pool_env
    broken_dir = _write_plugin(tmp_path, "poolbroken", "poolbroken", source="def oops(:\n    pass\n")
    good_dir = _write_plugin(tmp_path, "poolgood", "poolgood")
    state["plugin_ids"] += ["poolbroken", "poolgood"]
    # 模拟上次运行遗留、已不在本池的插件软链：必须被清理，不得继续暴露
    pool_sandbox = tmp_path / "plugin-pool" / "pool-fail"
    ghost_target = tmp_path / "plugin-data" / "ghost"
    ghost_target.mkdir(parents=True)
    (pool_sandbox / "plugin-data").mkdir(parents=True)
    (pool_sandbox / "plugin-data" / "ghost").symlink_to(ghost_target, target_is_directory=True)
    app = create_pool_worker(
        "pool-fail",
        [
            _spec(tmp_path, "poolbroken", broken_dir, host.issue_token("poolbroken")),
            _spec(tmp_path, "poolgood", good_dir, host.issue_token("poolgood")),
            # 缺少令牌的插件同样只标记失败
            _spec(tmp_path, "poolnotoken", good_dir),
        ],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(tmp_path / "plugin-pool" / "pool-fail"),
    )
    assert "_notifyhub_plugin_poolbroken" not in sys.modules
    assert not (pool_sandbox / "plugin-data" / "ghost").exists()
    assert ghost_target.is_dir()
    # 无上下文时属性探测返回 False 而非抛出 RuntimeError
    assert hasattr(app.state.pool_router, "plugin_data_dir") is False
    with TestClient(app) as client:
        health = client.get("/__health").json()
        assert health["plugins"]["poolbroken"]["status"] == "failed"
        assert "SyntaxError" in health["plugins"]["poolbroken"]["error"] or health["plugins"]["poolbroken"]["error"]
        assert health["plugins"]["poolgood"]["status"] == "ok"
        assert health["plugins"]["poolnotoken"]["status"] == "failed"
        assert set(health["failed"]) == {"poolbroken", "poolnotoken"}

        assert client.get("/__plugins/poolbroken/health").status_code == 503
        assert client.get("/__plugins/poolgood/health").status_code == 200
        assert client.post("/__plugins/poolbroken/activate").status_code == 503
        assert client.post("/__plugins/poolgood/activate").status_code == 200
        assert client.get("/api/plugins/poolgood/probe").status_code == 200
        assert client.get("/api/plugins/poolbroken/anything").status_code == 503


def test_plugin_log_prefix(pool_env, caplog):
    tmp_path, store, host, state = pool_env
    plugin_dir = _write_plugin(tmp_path, "poollog", "poollog")
    state["plugin_ids"].append("poollog")
    caplog.set_level(logging.INFO)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s|%(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        app = create_pool_worker(
            "pool-log",
            [_spec(tmp_path, "poollog", plugin_dir, host.issue_token("poollog"))],
            ipc_socket=str(host.socket_path),
            sandbox_dir=str(tmp_path / "plugin-pool" / "pool-log"),
        )
        assert any(isinstance(item, PluginLogPrefixFilter) for item in handler.filters)
        with TestClient(app) as client:
            assert client.post("/__plugins/poollog/activate").status_code == 200
            assert client.get("/api/plugins/poollog/log").status_code == 200
            logging.getLogger("notifyhub.unrelated").info("无归属日志")
        output = stream.getvalue()
        assert "_notifyhub_plugin_poollog|[plugin:poollog] 插件日志 poollog" in output
        assert "thirdparty.lib|[plugin:poollog] 三方库日志 poollog" in output
        assert "notifyhub.unrelated|无归属日志" in output
        # lifespan 退出后过滤器被摘除
        assert not any(isinstance(item, PluginLogPrefixFilter) for item in handler.filters)
    finally:
        root.removeHandler(handler)

    # 过滤器单元行为：不重复加前缀、无法归属时保持原样
    log_filter = PluginLogPrefixFilter({"_notifyhub_plugin_x": "x"}, {"xm": "x"})
    record = logging.LogRecord("_notifyhub_plugin_x.sub", logging.INFO, __file__, 1, "100%% 完成 %s", ("ok",), None)
    log_filter.filter(record)
    log_filter.filter(record)
    assert record.getMessage() == "[plugin:x] 100% 完成 ok"
    plain = logging.LogRecord("other", logging.INFO, __file__, 1, "msg", None, None)
    log_filter.filter(plain)
    assert plain.getMessage() == "msg"
    with bind_plugin_context("xm"):
        ctx_record = logging.LogRecord("other", logging.INFO, __file__, 1, "msg", None, None)
        log_filter.filter(ctx_record)
    assert ctx_record.getMessage() == "[plugin:x] msg"
    # _notifyhub_plugin_x 不得误匹配 _notifyhub_plugin_x_y
    near = logging.LogRecord("_notifyhub_plugin_x_y", logging.INFO, __file__, 1, "msg", None, None)
    log_filter.filter(near)
    assert near.getMessage() == "msg"


def test_after_setup_filter_and_context_binding():
    import asyncio

    seen = []
    start = len(plugin_common._after_setup_hooks)
    try:
        with bind_plugin_context("hk_a"):
            plugin_common.after_setup("hk_a_manifest", "A")(lambda: seen.append(("a", current_plugin_id.get())))
        plugin_common.after_setup("hk_b", "B")(lambda: seen.append(("b", current_plugin_id.get())))
        logger = logging.getLogger("test.hooks")
        asyncio.run(plugin_common.run_after_setup_hooks(logger, "hk_a", plugin_aliases={"hk_a", "hk_a_manifest"}))
        assert seen == [("a", "hk_a")]
        seen.clear()
        asyncio.run(plugin_common.run_after_setup_hooks(logger, "hk_b"))
        assert seen == [("b", "hk_b")]
        seen.clear()
        # 自定义过滤之外的旧调用：执行全部钩子并按归属绑定上下文
        hooks = plugin_common._after_setup_hooks[start:]
        owners = plugin_common._after_setup_owners[start:]
        assert [item[0] for item in hooks] == ["hk_a_manifest", "hk_b"]
        assert owners == ["hk_a", None]
    finally:
        del plugin_common._after_setup_hooks[start:]
        del plugin_common._after_setup_owners[start:]


def test_schedule_plugin_scoped_operations():
    ids = []
    try:
        with bind_plugin_context("schedx"):
            ids.append(schedule.register_cron_job("*/5 * * * *", "x", lambda: None).id)
        with bind_plugin_context("schedy"):
            ids.append(schedule.register_cron_job("*/5 * * * *", "y", lambda: None).id)
        assert ids == ["schedx:<lambda>", "schedy:<lambda>"]
        assert schedule.registered_task_ids("schedx") == ["schedx:<lambda>"]
        assert set(ids) <= set(schedule.registered_task_ids())
        assert schedule.pause_plugin_jobs("schedx") == ["schedx:<lambda>"]
        assert schedule.resume_plugin_jobs("schedx") == ["schedx:<lambda>"]
        assert schedule.remove_plugin_jobs("schedx") == ["schedx:<lambda>"]
        assert schedule.registered_task_ids("schedx") == []
        assert schedule.registered_task_ids("schedy") == ["schedy:<lambda>"]
    finally:
        schedule.remove_plugin_jobs("schedx")
        schedule.remove_plugin_jobs("schedy")


def test_pool_cli_rejects_plaintext_token_and_requires_mode(tmp_path, monkeypatch):
    from notifyhub import plugin_worker

    config = tmp_path / "pool.json"
    config.write_text(
        json.dumps(
            {
                "pool_id": "p",
                "ipc_socket": "/tmp/x.sock",
                "sandbox_dir": str(tmp_path / "sb"),
                "plugins": [{"plugin_id": "a", "ipc_token": "plain"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="禁止包含明文"):
        plugin_worker._load_pool_config(config)

    monkeypatch.setattr(sys, "argv", ["plugin_worker", "--socket", str(tmp_path / "w.sock")])
    with pytest.raises(SystemExit):
        plugin_worker.main()

    monkeypatch.setenv("NOTIFY_PLUGIN_POOL_TOKENS_JSON", json.dumps({"a": "t1"}))
    assert plugin_worker._pop_pool_tokens_from_env() == {"a": "t1"}
    assert "NOTIFY_PLUGIN_POOL_TOKENS_JSON" not in os.environ


def test_pool_cli_subprocess_e2e(pool_env):
    """真实子进程：--pool-config + 环境变量令牌 + UDS，验证令牌与主控密钥不泄漏给插件。"""
    import subprocess
    import time

    import httpx

    tmp_path, store, host, state = pool_env
    plugin_dir = _write_plugin(tmp_path, "poolcli", "poolcli")
    store.save_plugin_config("poolcli", "CLI", {"token": "cli-cfg"})
    token = host.issue_token("poolcli")
    pool_sandbox = tmp_path / "plugin-pool" / "pool-cli"
    config = tmp_path / "pool-cli.json"
    spec = _spec(tmp_path, "poolcli", plugin_dir)
    config.write_text(
        json.dumps(
            {
                "pool_id": "pool-cli",
                "ipc_socket": str(host.socket_path),
                "sandbox_dir": str(pool_sandbox),
                "plugins": [spec],
            }
        ),
        encoding="utf-8",
    )
    worker_socket = host.socket_path.parent / "pool-cli.sock"
    env = {key: value for key, value in os.environ.items() if key not in ("PLUGIN_ID", "PLUGIN_DATA_DIR")}
    env["NOTIFY_PLUGIN_POOL_TOKENS_JSON"] = json.dumps({"poolcli": token})
    for key in SECRET_KEYS:
        env[key] = f"top-secret-{key}"
    process = subprocess.Popen(
        [sys.executable, "-m", "notifyhub.plugin_worker", "--pool-config", str(config), "--socket", str(worker_socket)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        transport = httpx.HTTPTransport(uds=str(worker_socket))
        with httpx.Client(transport=transport, base_url="http://pool", timeout=5.0) as client:
            deadline = time.time() + 60
            while True:
                assert process.poll() is None, process.stdout.read().decode(errors="replace")
                try:
                    if client.get("/__health").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                assert time.time() < deadline, "共享池 Worker 启动超时"
                time.sleep(0.2)
            assert client.get("/__health").json()["plugins"]["poolcli"]["status"] == "ok"
            assert client.post("/__plugins/poolcli/activate").status_code == 200
            data = client.get("/api/plugins/poolcli/probe").json()
            assert data["config"] == {"token": "cli-cfg"}
            assert data["pool_tokens_env"] is None
            assert data["leaked"] == []
            assert data["workdir"] == str(pool_sandbox)
        # 令牌不出现在命令行参数中
        args = subprocess.run(["ps", "-o", "args=", "-p", str(process.pid)], capture_output=True, text=True).stdout
        assert token not in args
        assert {item["task_id"] for item in store.list_tasks()} == {"poolcli:_tick"}
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        if process.stdout:
            process.stdout.close()


def test_identifier_conflicts_never_hijack_links_or_aliases(pool_env):
    """P1 manifest_id 与 P2 plugin_id 相同：后到者记为失败，不覆盖先到者的软链与别名。"""
    tmp_path, store, host, state = pool_env
    p1_dir = _write_plugin(tmp_path, "conflict_p1", "shared_x")
    p2_dir = _write_plugin(tmp_path, "shared_x", "shared_x_own")
    state["plugin_ids"] += ["conflict_p1", "shared_x"]
    store.save_plugin_config("shared_x", "P1", {"token": "p1-cfg"})
    pool_sandbox = tmp_path / "plugin-pool" / "pool-conflict"
    # 模拟上次运行遗留：shared_x 软链曾指向 P2 目录，本次必须归还给先到者 P1
    stale_p2_data = tmp_path / "plugin-data" / "shared_x"
    stale_p2_data.mkdir(parents=True)
    (pool_sandbox / "plugin-data").mkdir(parents=True)
    (pool_sandbox / "plugin-data" / "shared_x").symlink_to(stale_p2_data, target_is_directory=True)
    app = create_pool_worker(
        "pool-conflict",
        [
            _spec(tmp_path, "conflict_p1", p1_dir, host.issue_token("conflict_p1", "shared_x")),
            _spec(tmp_path, "shared_x", p2_dir, host.issue_token("shared_x", "shared_x_own")),
            # 完全重复的 plugin_id 同样不得覆盖已有插件
            _spec(tmp_path, "conflict_p1", p2_dir, "dup-token"),
        ],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(pool_sandbox),
    )
    assert "_notifyhub_plugin_shared_x" not in sys.modules
    p1_data = (tmp_path / "plugin-data" / "conflict_p1").resolve()
    p1_conf = (tmp_path / "plugin-sandbox" / "conflict_p1" / "conf" / "shared_x").resolve()
    assert (pool_sandbox / "plugin-data" / "shared_x").resolve() == p1_data
    assert (pool_sandbox / "conf" / "shared_x").resolve() == p1_conf
    assert not (pool_sandbox / "plugin-data" / "shared_x_own").exists()
    assert not (pool_sandbox / "conf" / "shared_x_own").exists()

    with TestClient(app) as client:
        health = client.get("/__health").json()
        assert health["plugins"]["conflict_p1"]["status"] == "ok"
        assert health["plugins"]["shared_x"]["status"] == "failed"
        assert "标识符冲突" in health["failed"]["shared_x"]
        assert any(key.startswith("conflict_p1#duplicate-") for key in health["failed"])
        assert "conflict_p1" not in health["failed"]
        # 控制端点按规范 plugin_id 精确匹配：shared_x 指冲突失败的 P2，而非 P1 的别名
        assert client.get("/__plugins/shared_x/health").status_code == 503
        assert client.post("/__plugins/shared_x/activate").status_code == 503
        assert client.get("/__plugins/conflict_p1/health").status_code == 200
        assert client.post("/__plugins/conflict_p1/activate").status_code == 200
        # P1 按 manifest_id 路由正常服务并读写自身目录
        resp = client.get("/api/plugins/shared_x/probe")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["pid"] == "conflict_p1"
        assert data["config"] == {"token": "p1-cfg"}
    (pool_sandbox / "plugin-data" / "shared_x" / "via_alias.txt").write_text("p1", encoding="utf-8")
    assert (p1_data / "via_alias.txt").read_text() == "p1"
    assert (p1_data / "data.txt").read_text() == "conflict_p1"
    assert not (stale_p2_data / "via_alias.txt").exists()


def test_identifier_conflict_reverse_order(pool_env):
    """先加载 plugin_id=shared_y，后到插件的 manifest_id=shared_y 冲突：后到者失败，先到者不受影响。"""
    tmp_path, store, host, state = pool_env
    owner_dir = _write_plugin(tmp_path, "shared_y", "shared_y")
    late_dir = _write_plugin(tmp_path, "late_p", "shared_y")
    state["plugin_ids"] += ["shared_y", "late_p"]
    pool_sandbox = tmp_path / "plugin-pool" / "pool-rev"
    app = create_pool_worker(
        "pool-rev",
        [
            _spec(tmp_path, "shared_y", owner_dir, host.issue_token("shared_y")),
            _spec(tmp_path, "late_p", late_dir, host.issue_token("late_p", "shared_y")),
        ],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(pool_sandbox),
    )
    assert (pool_sandbox / "plugin-data" / "shared_y").resolve() == (tmp_path / "plugin-data" / "shared_y").resolve()
    assert not (pool_sandbox / "plugin-data" / "late_p").exists()
    with TestClient(app) as client:
        health = client.get("/__health").json()
        assert health["plugins"]["shared_y"]["status"] == "ok"
        assert health["plugins"]["late_p"]["status"] == "failed"
        assert "manifest_id=shared_y" in health["failed"]["late_p"]
        assert client.post("/__plugins/shared_y/activate").status_code == 200
        assert client.get("/api/plugins/shared_y/probe").json()["pid"] == "shared_y"


def test_legacy_loader_path_keeps_system_task_ids(tmp_path, monkeypatch):
    """非 Worker 旧路径（无 PLUGIN_ID、无 plugin_id_override）：不额外绑定上下文，任务 ID 仍为 system:<func>。"""
    import asyncio

    from fastapi import FastAPI

    from notifyhub.plugin_loader import PluginLoader

    monkeypatch.setenv("INSTALL_PLUGIN_REQUIREMENTS", "0")
    monkeypatch.delenv("PLUGIN_ID", raising=False)
    plugin_dir = tmp_path / "plugins" / "legacy_dir"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "manifest.json").write_text(json.dumps({"id": "legacy_manifest", "version": "1"}), encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(
        """
from notifyhub.controller.schedule import register_cron_job
from notifyhub.plugin_pool_context import current_plugin_id
from notifyhub.plugins.common import after_setup

IMPORT_CTX = current_plugin_id.get()
SETUP_CTX = []

def legacy_import_job():
    return None

def legacy_setup_job():
    return None

register_cron_job("*/5 * * * *", "导入期任务", legacy_import_job)

@after_setup("legacy_manifest", "旧版钩子")
def _setup():
    SETUP_CTX.append(current_plugin_id.get())
    register_cron_job("*/5 * * * *", "钩子任务", legacy_setup_job)
""",
        encoding="utf-8",
    )

    class _FakeStore:
        def get_plugin_data(self, plugin_id):
            return None

    # 隔离全局钩子表：旧版全量调用会执行全部钩子，避免其他测试遗留钩子干扰
    saved_hooks = list(plugin_common._after_setup_hooks)
    saved_owners = list(plugin_common._after_setup_owners)
    plugin_common._after_setup_hooks.clear()
    plugin_common._after_setup_owners.clear()
    hooks_before = 0
    previous_store = Server._store
    Server.configure(None)
    try:
        loader = PluginLoader(FastAPI(), _FakeStore())
        assert loader.load_one(plugin_dir, tmp_path / "runtime") is not None
        module = sys.modules["_notifyhub_plugin_legacy_manifest"]
        assert module.IMPORT_CTX is None
        assert plugin_common._after_setup_owners[hooks_before:] == [None]
        asyncio.run(plugin_common.run_after_setup_hooks(logging.getLogger("test.legacy")))
        assert module.SETUP_CTX == [None]
        ids = set(schedule.registered_task_ids("system"))
        assert {"system:legacy_import_job", "system:legacy_setup_job"} <= ids
        assert schedule.registered_task_ids("legacy_manifest") == []

        # 设置了 PLUGIN_ID（单插件 Worker）时按 PLUGIN_ID 绑定，任务 ID 与 IPC 身份一致
        monkeypatch.setenv("PLUGIN_ID", "legacy_dir")
        asyncio.run(plugin_common.run_after_setup_hooks(logging.getLogger("test.legacy")))
        assert module.SETUP_CTX == [None, "legacy_dir"]
        assert schedule.registered_task_ids("legacy_dir") == ["legacy_dir:legacy_setup_job"]
    finally:
        for job_id in ("system:legacy_import_job", "system:legacy_setup_job"):
            if schedule._scheduler.get_job(job_id):
                schedule._scheduler.remove_job(job_id)
        schedule.remove_plugin_jobs("legacy_dir")
        plugin_common._after_setup_hooks[:] = saved_hooks
        plugin_common._after_setup_owners[:] = saved_owners
        sys.modules.pop("_notifyhub_plugin_legacy_manifest", None)
        Server.configure(previous_store)


# 在通用插件源码基础上追加：导入期注册定时任务、非标准前缀路由与 WebSocket 端点
EXTRA_SOURCE = '''
from fastapi import WebSocket


def _import_tick():
    server._store.cache_set("import_tick", PID)


register_cron_job("*/7 * * * *", PID + " 导入期任务", _import_tick)

odd___ROUTER__ = APIRouter(prefix="/odd-" + PID)


@odd___ROUTER__.get("/ping")
def odd_ping():
    return {"pid": PID, "ctx": current_plugin_id.get()}


@odd___ROUTER__.websocket("/ws")
async def odd_ws(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_json({"pid": PID, "ctx": current_plugin_id.get()})
    await websocket.close()


@__ROUTER__.websocket("/ws")
async def std_ws(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_json({"pid": PID})
    await websocket.close()
'''


def _write_extra_plugin(root: Path, plugin_id: str) -> Path:
    body = (PLUGIN_SOURCE + EXTRA_SOURCE).replace("__PID__", plugin_id).replace("__MID__", plugin_id)
    body = body.replace("__ROUTER__", f"{plugin_id}_router")
    return _write_plugin(root, plugin_id, plugin_id, source=body)


def _run_job_in_thread(job_id):
    job = _job(job_id)
    runner = threading.Thread(target=job.func, args=job.args, kwargs=job.kwargs)
    runner.start()
    runner.join(10)


def test_import_time_jobs_paused_until_own_first_activation(pool_env):
    tmp_path, store, host, state = pool_env
    a_dir = _write_extra_plugin(tmp_path, "impa")
    b_dir = _write_extra_plugin(tmp_path, "impb")
    state["plugin_ids"] += ["impa", "impb"]
    app = create_pool_worker(
        "pool-imp",
        [
            _spec(tmp_path, "impa", a_dir, host.issue_token("impa")),
            _spec(tmp_path, "impb", b_dir, host.issue_token("impb")),
        ],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(tmp_path / "plugin-pool" / "pool-imp"),
    )
    # 加载完成、尚未激活任何插件：导入期任务全部处于暂停
    assert _job("impa:_import_tick").next_run_time is None
    assert _job("impb:_import_tick").next_run_time is None

    with TestClient(app) as client:
        # 先激活 A：A 的导入期与钩子任务运行，B 的导入期任务保持暂停
        assert client.post("/__plugins/impa/activate").status_code == 200
        assert _job("impa:_import_tick").next_run_time is not None
        assert _job("impa:_tick").next_run_time is not None
        assert _job("impb:_import_tick").next_run_time is None
        assert _job("impb:_tick") is None

        # 首次激活 B：B 的导入期任务恢复，且 A 不受影响
        assert client.post("/__plugins/impb/activate").status_code == 200
        assert _job("impb:_import_tick").next_run_time is not None
        assert _job("impb:_tick").next_run_time is not None
        assert _job("impa:_import_tick").next_run_time is not None

        # B 的导入期任务可正常执行，使用 B 自己的令牌与缓存命名空间
        _run_job_in_thread("impb:_import_tick")
        rows = _cache_rows(store)
        assert rows["plugin:impb:import_tick"] == ("plugin:impb", "impb")
        runs = {item["task_id"]: item["status"] for item in store.list_task_runs()}
        assert runs == {"impb:_import_tick": "success"}
        # prune 不会误删导入期任务
        task_ids = {item["task_id"] for item in store.list_tasks()}
        assert {"impa:_import_tick", "impa:_tick", "impb:_import_tick", "impb:_tick"} <= task_ids

        # 停用 B 再激活 A（已激活状态不变）不会唤醒 B；重新激活 B 恢复其全部任务
        assert client.post("/__plugins/impb/deactivate").status_code == 200
        assert _job("impb:_import_tick").next_run_time is None
        assert _job("impb:_tick").next_run_time is None
        assert client.post("/__plugins/impa/reactivate").status_code == 200
        assert _job("impb:_import_tick").next_run_time is None
        assert client.post("/__plugins/impb/reactivate").status_code == 200
        assert _job("impb:_import_tick").next_run_time is not None
        assert _job("impb:_tick").next_run_time is not None


def test_nonstandard_prefix_and_websocket_routes_blocked_when_inactive(pool_env):
    from starlette.websockets import WebSocketDisconnect

    tmp_path, store, host, state = pool_env
    plugin_dir = _write_extra_plugin(tmp_path, "oddp")
    state["plugin_ids"].append("oddp")
    app = create_pool_worker(
        "pool-odd",
        [_spec(tmp_path, "oddp", plugin_dir, host.issue_token("oddp"))],
        ipc_socket=str(host.socket_path),
        sandbox_dir=str(tmp_path / "plugin-pool" / "pool-odd"),
    )

    def _ws_rejected(client, path):
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(path) as ws:
                ws.receive_json()
        return excinfo.value.code

    with TestClient(app) as client:
        # 非 /api/plugins/<plugin_id> 前缀的路由：未激活即由路由依赖拦截
        resp = client.get("/api/plugins/odd-oddp/ping")
        assert resp.status_code == 503 and resp.json() == {"detail": "plugin deactivated"}
        assert _ws_rejected(client, "/api/plugins/odd-oddp/ws") == 1013
        assert _ws_rejected(client, "/api/plugins/oddp/ws") == 1013

        assert client.post("/__plugins/oddp/activate").status_code == 200
        assert client.get("/api/plugins/odd-oddp/ping").json() == {"pid": "oddp", "ctx": "oddp"}
        with client.websocket_connect("/api/plugins/odd-oddp/ws") as ws:
            assert ws.receive_json() == {"pid": "oddp", "ctx": "oddp"}
        with client.websocket_connect("/api/plugins/oddp/ws") as ws:
            assert ws.receive_json() == {"pid": "oddp"}

        assert client.post("/__plugins/oddp/deactivate").status_code == 200
        assert client.get("/api/plugins/odd-oddp/ping").status_code == 503
        assert _ws_rejected(client, "/api/plugins/odd-oddp/ws") == 1013
        assert _ws_rejected(client, "/api/plugins/oddp/ws") == 1013

        assert client.post("/__plugins/oddp/reactivate").status_code == 200
        assert client.get("/api/plugins/odd-oddp/ping").status_code == 200
