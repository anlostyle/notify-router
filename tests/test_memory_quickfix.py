"""内存低风险快修回归：task_runs 清理、schema v3 迁移、IPC 有界线程池/长连接复用、内存回收与 Worker 延迟导入。"""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from notifyhub import plugin_ipc
from notifyhub.plugin_ipc import IPCStoreClient, PluginIPCHost
from notifyhub.store import Store, migrations
from notifyhub.store import maintenance as maintenance_mod
from notifyhub.store.db import connect, prepare_db

NOW = datetime(2026, 12, 16, 3, 0, 0)


def _ts(value: datetime) -> str:
    return value.isoformat(sep=" ", timespec="microseconds")


def _short_socket_dir(tmp_path) -> Path:
    digest = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]
    return Path(f"/tmp/nh-mq-test-{digest}")


def _index_names(db, table="task_runs"):
    return {row[1] for row in db.execute(f"PRAGMA index_list({table})").fetchall()}


# ---------------------------------------------------------------------------
# Schema v3 迁移
# ---------------------------------------------------------------------------


def _downgrade_to_v2(db_path: Path):
    """把最新库人为回退为 v2 形态（删除 v3 索引与迁移记录），模拟 0.7.0 存量库。"""
    db = sqlite3.connect(db_path)
    try:
        db.execute("DROP INDEX IF EXISTS idx_task_runs_started_at")
        db.execute("DELETE FROM schema_migrations WHERE version = 3")
        db.execute("PRAGMA user_version = 2")
        now = "2026-12-01 00:00:00"
        db.execute(
            """INSERT INTO outbox (id, route_id, route_name, title, content, status, created_at, updated_at)
               VALUES ('ob-pending', 'r1', '默认路由', '待投递', '正文', 'pending', ?, ?),
                      ('ob-retry', 'r1', '默认路由', '重试中', '正文', 'pending', ?, ?)""",
            (now, now, now, now),
        )
        db.execute(
            """INSERT INTO deliveries (outbox_id, channel_name, status, attempts, next_attempt_at, created_at, updated_at)
               VALUES ('ob-pending', 'hook', 'pending', 0, 0, ?, ?),
                      ('ob-retry', 'hook', 'retry', 2, 0, ?, ?)""",
            (now, now, now, now),
        )
        db.execute(
            "INSERT INTO task_runs (task_id, status, started_at) VALUES ('demo:sync', 'success', ?)",
            (now,),
        )
        db.commit()
    finally:
        db.close()


def test_fresh_db_has_task_runs_started_at_index(tmp_path):
    store = Store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == migrations.LATEST_SCHEMA_VERSION == 3
        assert "idx_task_runs_started_at" in _index_names(db)


def test_v2_to_v3_migration_is_idempotent_and_keeps_pending_retry(tmp_path):
    db_path = tmp_path / "db" / "main.db"
    prepare_db(db_path)
    _downgrade_to_v2(db_path)

    for _ in range(3):
        prepare_db(db_path)
        with connect(db_path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 3
            assert "idx_task_runs_started_at" in _index_names(db)
            versions = [r[0] for r in db.execute("SELECT version FROM schema_migrations ORDER BY version")]
            assert versions == [1, 2, 3]
            statuses = sorted(r[0] for r in db.execute("SELECT status FROM deliveries"))
            assert statuses == ["pending", "retry"]
            assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 2
            assert db.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 1

    backups = list((tmp_path / "db").glob("main.db.backup-v2-to-v3-*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    with sqlite3.connect(backups[0]) as bdb:
        assert "idx_task_runs_started_at" not in _index_names(bdb)
        assert bdb.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 2


# ---------------------------------------------------------------------------
# task_runs 维护清理
# ---------------------------------------------------------------------------


def _insert_runs(store, rows):
    with store.connect() as db:
        db.executemany(
            "INSERT INTO task_runs (task_id, status, started_at, finished_at, error) VALUES (?, ?, ?, ?, '')",
            rows,
        )


def _set_app(store, **values):
    config = store.config
    config.setdefault("app", {}).update(values)
    store.save_config(config)


def test_maintain_prunes_task_runs_by_retention_and_fixes_orphans(tmp_path):
    store = Store(tmp_path)
    _set_app(store, task_run_retention_days=7)
    store._maintenance.prune_batch_size = 3
    store._maintenance.prune_batch_pause = 0
    old = [("a:old", "success", _ts(NOW - timedelta(days=10, minutes=i)), None) for i in range(8)]
    fresh = [("a:new", "success", _ts(NOW - timedelta(days=1, minutes=i)), None) for i in range(4)]
    orphan = [("a:orphan", "running", _ts(NOW - timedelta(days=2)), None)]
    live = [("a:live", "running", _ts(NOW - timedelta(hours=2)), None)]
    _insert_runs(store, old + fresh + orphan + live)

    result = store.maintain(NOW)

    assert result["task_runs"] == 8
    with store.connect() as db:
        rows = {r["task_id"]: dict(r) for r in db.execute("SELECT * FROM task_runs WHERE task_id != 'a:new'")}
        assert db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id='a:new'").fetchone()[0] == 4
        assert db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id='a:old'").fetchone()[0] == 0
    assert rows["a:orphan"]["status"] == "failed"
    assert rows["a:orphan"]["error"] == "interrupted or timed out"
    assert rows["a:orphan"]["finished_at"] == _ts(NOW)
    assert rows["a:live"]["status"] == "running"
    assert rows["a:live"]["finished_at"] is None


def test_maintain_caps_task_runs_per_task_in_batches(tmp_path):
    store = Store(tmp_path)
    _set_app(store, task_run_retention_days=30, task_run_max_per_task=50)
    store._maintenance.prune_batch_size = 7
    store._maintenance.prune_batch_pause = 0
    rows = [("b:busy", "success", _ts(NOW - timedelta(hours=1, seconds=i)), None) for i in range(120)]
    rows += [("b:quiet", "success", _ts(NOW - timedelta(hours=1, seconds=i)), None) for i in range(10)]
    _insert_runs(store, rows)
    with store.connect() as db:
        newest_ids = [r[0] for r in db.execute("SELECT id FROM task_runs WHERE task_id='b:busy' ORDER BY id DESC LIMIT 50")]

    result = store.maintain(NOW)

    assert result["task_runs"] == 70
    with store.connect() as db:
        kept = [r[0] for r in db.execute("SELECT id FROM task_runs WHERE task_id='b:busy' ORDER BY id DESC")]
        assert kept == newest_ids
        assert db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id='b:quiet'").fetchone()[0] == 10


def test_maintain_caps_interleaved_task_ids_independently(tmp_path):
    store = Store(tmp_path)
    _set_app(store, task_run_retention_days=30, task_run_max_per_task=50)
    store._maintenance.prune_batch_size = 4
    store._maintenance.prune_batch_pause = 0
    counts = {"c:a": 130, "c:b": 75, "c:c": 50, "c:d": 3}
    rows = []
    # 多任务交错插入，id 不连续，验证按各自 cutoff_id 精确保留
    for i in range(max(counts.values())):
        for task_id, total in counts.items():
            if i < total:
                rows.append((task_id, "success", _ts(NOW - timedelta(hours=1, seconds=i)), None))
    _insert_runs(store, rows)
    with store.connect() as db:
        expected = {
            task_id: [
                r[0]
                for r in db.execute(
                    "SELECT id FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 50", (task_id,)
                )
            ]
            for task_id in counts
        }

    result = store.maintain(NOW)

    assert result["task_runs"] == (130 - 50) + (75 - 50)
    with store.connect() as db:
        for task_id in counts:
            kept = [r[0] for r in db.execute("SELECT id FROM task_runs WHERE task_id=? ORDER BY id DESC", (task_id,))]
            assert kept == expected[task_id]
    # 再次维护幂等，不再删除
    assert store.maintain(NOW)["task_runs"] == 0


@pytest.mark.parametrize(
    ("raw_days", "raw_max", "expected_days", "expected_max"),
    [
        (None, None, 14, 500),
        ("bad", "bad", 14, 500),
        (0, 1, 1, 50),
        (9999, 10**9, 365, 50000),
    ],
)
def test_task_run_config_defaults_and_bounds(raw_days, raw_max, expected_days, expected_max):
    app = {}
    if raw_days is not None:
        app["task_run_retention_days"] = raw_days
    if raw_max is not None:
        app["task_run_max_per_task"] = raw_max
    assert (
        maintenance_mod._bounded_int(
            app, "task_run_retention_days", maintenance_mod.TASK_RUN_RETENTION_DAYS_DEFAULT,
            maintenance_mod.TASK_RUN_RETENTION_DAYS_RANGE,
        )
        == expected_days
    )
    assert (
        maintenance_mod._bounded_int(
            app, "task_run_max_per_task", maintenance_mod.TASK_RUN_MAX_PER_TASK_DEFAULT,
            maintenance_mod.TASK_RUN_MAX_PER_TASK_RANGE,
        )
        == expected_max
    )


def test_maintain_runs_incremental_vacuum_only_when_enabled(tmp_path, monkeypatch):
    store = Store(tmp_path)
    executed = []
    original_connect = store._maintenance._connect

    class _Spy:
        def __init__(self, db):
            self._db = db

        def execute(self, sql, *args):
            executed.append(sql)
            return self._db.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._db, name)

        def __enter__(self):
            self._db.__enter__()
            return self

        def __exit__(self, *exc):
            return self._db.__exit__(*exc)

    store._maintenance._connect = lambda: _Spy(original_connect())
    store.maintain(NOW)
    assert any("PRAGMA optimize" in sql for sql in executed)
    assert not any("incremental_vacuum" in sql for sql in executed)

    # 切换为 INCREMENTAL auto_vacuum 后才执行增量回收
    db = sqlite3.connect(store.db_path)
    db.execute("PRAGMA auto_vacuum = INCREMENTAL")
    db.execute("VACUUM")
    db.close()
    executed.clear()
    store.maintain(NOW)
    assert any("incremental_vacuum(2000)" in sql for sql in executed)
    assert not any(sql.strip().upper() == "VACUUM" for sql in executed)


# ---------------------------------------------------------------------------
# 进程内存回收
# ---------------------------------------------------------------------------


def test_release_process_memory_is_safe_on_current_platform():
    maintenance_mod._release_process_memory()


def test_release_process_memory_swallows_malloc_trim_errors(monkeypatch):
    def broken_trim(_pad):
        raise OSError("模拟 malloc_trim 不可用")

    monkeypatch.setattr(maintenance_mod, "_malloc_trim", broken_trim)
    monkeypatch.setattr(maintenance_mod, "_malloc_trim_resolved", True)
    maintenance_mod._release_process_memory()


def test_maintain_and_daily_backup_release_memory(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(maintenance_mod, "_release_process_memory", lambda: calls.append(True))
    store = Store(tmp_path)
    store.maintain(NOW)
    assert len(calls) == 1
    store._daily_backup(NOW.date())
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# IPC 有界线程池 + HTTP/1.1 Keep-Alive
# ---------------------------------------------------------------------------


@pytest.fixture
def ipc_env(tmp_path):
    store = Store(tmp_path)
    sock_dir = _short_socket_dir(tmp_path)
    hosts = []

    def make_host(**kwargs):
        host = PluginIPCHost(store, sock_dir / f"ipc{len(hosts)}.sock", **kwargs)
        host.ensure_started()
        hosts.append(host)
        return host

    yield store, make_host
    for host in hosts:
        host.stop()
    shutil.rmtree(sock_dir, ignore_errors=True)


def _raw_request(sock, token, path="/ipc/v1/system/site-url", extra=""):
    sock.sendall(
        (
            f"GET {path} HTTP/1.1\r\nHost: host-ipc\r\nX-Plugin-Token: {token}\r\n{extra}\r\n"
        ).encode()
    )
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = int(next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")))
    while len(body) < length:
        body += sock.recv(4096)
    return head + b"\r\n\r\n" + body


def test_ipc_host_reuses_keepalive_connection(ipc_env):
    _store, make_host = ipc_env
    host = make_host()
    assert host.max_workers == plugin_ipc.DEFAULT_IPC_MAX_WORKERS
    token = host.issue_token("plugin_a")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(str(host.socket_path))
        for _ in range(3):
            resp = _raw_request(sock, token)
            assert resp.startswith(b"HTTP/1.1 200")
            assert b"Connection: keep-alive" in resp
        # 客户端显式要求关闭时服务端响应后关闭连接
        resp = _raw_request(sock, token, extra="Connection: close\r\n")
        assert resp.startswith(b"HTTP/1.1 200")
        assert b"Connection: close" in resp
        assert sock.recv(1) == b""


def test_ipc_host_conservative_mode_prevents_keepalive_starvation(ipc_env):
    _store, make_host = ipc_env
    host = make_host(max_workers=4, max_pending=0)
    assert host._server.is_saturated() is False
    token = host.issue_token("plugin_a")
    held = []
    try:
        # 第 1 条长连接：低于保守阈值（4 // 2 = 2），保持 keep-alive
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        first.settimeout(5)
        first.connect(str(host.socket_path))
        held.append(first)
        resp = _raw_request(first, token)
        assert b"Connection: keep-alive" in resp
        # 第 2 条空闲连接：只连不发，持续占用一个工作线程
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second.connect(str(host.socket_path))
        held.append(second)
        deadline = time.time() + 5
        while host._server.inflight < 2 and time.time() < deadline:
            time.sleep(0.01)
        assert host._server.inflight == 2
        assert host._server.is_saturated() is True

        # 新连接不被饿死：立即得到响应，且响应后被主动关闭以归还线程
        for _ in range(3):
            started = time.time()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as fresh:
                fresh.settimeout(5)
                fresh.connect(str(host.socket_path))
                resp = _raw_request(fresh, token)
                assert resp.startswith(b"HTTP/1.1 200")
                assert b"Connection: close" in resp
                assert fresh.recv(1) == b""
            assert time.time() - started < 2

        # 已有长连接在保守模式下的下一次响应也会被关闭
        resp = _raw_request(first, token)
        assert b"Connection: close" in resp
        assert first.recv(1) == b""
    finally:
        for sock in held:
            sock.close()


def test_ipc_client_pool_limits():
    client = IPCStoreClient("/tmp/nh-unused.sock", "t", "p", "/tmp/nh-unused")
    http_client = client._new_client()
    try:
        pool = http_client._transport._pool
        assert pool._max_connections == 2
        # keepalive 必须等于 max_connections，规避 httpcore 误关已分配连接导致的 ReadTimeout
        assert pool._max_keepalive_connections == pool._max_connections
        assert pool._keepalive_expiry == 10.0
    finally:
        http_client.close()
    assert plugin_ipc.DEFAULT_IPC_MAX_WORKERS == 24
    assert plugin_ipc.DEFAULT_IPC_REQUEST_TIMEOUT == 15.0


def test_ipc_host_max_workers_env_override(ipc_env, monkeypatch):
    _store, make_host = ipc_env
    monkeypatch.setenv(plugin_ipc.IPC_MAX_WORKERS_ENV, "3")
    assert make_host().max_workers == 3
    monkeypatch.setenv(plugin_ipc.IPC_MAX_WORKERS_ENV, "not-a-number")
    assert make_host().max_workers == plugin_ipc.DEFAULT_IPC_MAX_WORKERS


def test_ipc_host_bounded_pool_rejects_overflow_and_stops_fast(ipc_env):
    _store, make_host = ipc_env
    host = make_host(max_workers=1, max_pending=0)
    token = host.issue_token("plugin_a")
    busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    busy.settimeout(5)
    busy.connect(str(host.socket_path))
    try:
        # 占满唯一工作线程（服务端已满载，响应后会主动关闭 keep-alive）
        resp = _raw_request(busy, token)
        assert resp.startswith(b"HTTP/1.1 200")
        assert b"Connection: close" in resp
    finally:
        busy.close()

    # 再次占用唯一线程（只连不发，线程阻塞在读取请求行上）
    idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    idle.connect(str(host.socket_path))
    deadline = time.time() + 5
    while host._server.inflight < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert host._server.inflight == 1
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as overflow:
            overflow.settimeout(5)
            overflow.connect(str(host.socket_path))
            # 超限连接被安全关闭，服务线程不崩溃
            assert overflow.recv(1) == b""
        started = time.time()
        host.stop()
        assert time.time() - started < 5
    finally:
        idle.close()
    assert not host.socket_path.exists()


# ---------------------------------------------------------------------------
# IPCStoreClient 长连接复用与重试语义
# ---------------------------------------------------------------------------


def _make_client(host, plugin_id="plugin_a"):
    token = host.issue_token(plugin_id)
    return IPCStoreClient(host.socket_path, token, plugin_id, host.socket_path.parent / "data")


def test_ipc_client_reuses_single_httpx_client_and_close(ipc_env, monkeypatch):
    store, make_host = ipc_env
    store.save_config({"app": {"site_url": "https://reuse.example.invalid"}, "channels": [], "routes": []})
    host = make_host()
    client = _make_client(host)
    created = []
    original = client._new_client

    def counting():
        created.append(True)
        return original()

    monkeypatch.setattr(client, "_new_client", counting)
    for _ in range(5):
        assert client.site_url == "https://reuse.example.invalid"
    client.cache_set("k", {"v": 1})
    assert client.cache_get("k") == {"v": 1}
    assert len(created) == 1

    shared = client._client
    client.close()
    assert client._client is None
    assert shared.is_closed
    client.close()  # 重复关闭安全
    assert client.site_url == "https://reuse.example.invalid"
    assert len(created) == 2
    client.close()


class _FailingClient:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def request(self, *args, **kwargs):
        self.calls += 1
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [httpx.RemoteProtocolError("断开"), httpx.ReadError("断开"), httpx.WriteError("断开")],
)
def test_ipc_client_retries_get_put_once_on_dropped_connection(ipc_env, exc):
    store, make_host = ipc_env
    store.save_config({"app": {"site_url": "https://retry.example.invalid"}, "channels": [], "routes": []})
    host = make_host()
    client = _make_client(host)

    stale = _FailingClient(exc)
    client._client = stale
    assert client.site_url == "https://retry.example.invalid"
    assert stale.calls == 1

    stale = _FailingClient(exc)
    client._client = stale
    assert client.cache_set("k2", [1, 2])["saved"] is True
    assert stale.calls == 1
    client._client = None
    assert client.cache_get("k2") == [1, 2]
    client.close()


def test_ipc_client_get_retry_is_single_shot(ipc_env, monkeypatch):
    _store, make_host = ipc_env
    host = make_host()
    client = _make_client(host)
    client._client = _FailingClient(httpx.ReadError("断开"))
    retry = _FailingClient(httpx.ReadError("仍然断开"))

    class _Ctx:
        def __enter__(self):
            return retry

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(client, "_new_client", lambda: _Ctx())
    with pytest.raises(httpx.ReadError):
        client.site_url
    assert retry.calls == 1


def test_ipc_client_never_retries_post(ipc_env, monkeypatch):
    store, make_host = ipc_env
    host = make_host()
    client = _make_client(host)
    stale = _FailingClient(httpx.RemoteProtocolError("断开"))
    client._client = stale
    monkeypatch.setattr(client, "_new_client", lambda: pytest.fail("POST 不得重建连接重试"))
    with pytest.raises(httpx.RemoteProtocolError):
        client.enqueue_router("r1", "标题", "正文")
    with pytest.raises(httpx.RemoteProtocolError):
        client.start_task_run("plugin_a:job")
    assert stale.calls == 2
    assert store.delivery_status() == []
    assert store.list_task_runs() == []


def test_ipc_client_concurrent_requests_share_client(ipc_env):
    store, make_host = ipc_env
    store.save_config({"app": {"site_url": "https://mt.example.invalid"}, "channels": [], "routes": []})
    host = make_host()
    client = _make_client(host)
    errors = []

    def worker():
        try:
            for _ in range(10):
                assert client.site_url == "https://mt.example.invalid"
        except Exception as exc:  # pragma: no cover - 失败时输出
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errors == []
    client.close()


# ---------------------------------------------------------------------------
# Worker 延迟导入与生命周期关闭
# ---------------------------------------------------------------------------


def test_plugin_worker_import_does_not_load_store_facade():
    code = (
        "import sys\n"
        "import notifyhub.plugin_worker\n"
        "loaded = sorted(m for m in sys.modules if m in ('notifyhub.store.facade', 'notifyhub.store.migrations'))\n"
        "assert loaded == [], loaded\n"
        "from notifyhub.store import Store\n"
        "assert 'notifyhub.store.facade' in sys.modules and Store.__name__ == 'Store'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_ipc_worker_lifespan_closes_store_client(ipc_env, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from notifyhub.plugin_worker import create_worker

    for key in ("WORKDIR", "PLUGIN_ID", "PLUGIN_DATA_DIR"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("PLUGIN_TASKS_ENABLED", "0")
    store, make_host = ipc_env
    host = make_host()
    token = host.issue_token("lifespan_demo")
    plugin_dir = tmp_path / "plugins-src" / "lifespan_demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "manifest.json").write_text(
        json.dumps({"id": "lifespan_demo", "name": "Lifespan Demo", "version": "1.0.0"}), encoding="utf-8"
    )
    (plugin_dir / "__init__.py").write_text("", encoding="utf-8")

    closed = []
    monkeypatch.setattr(IPCStoreClient, "close", lambda self: closed.append(self.plugin_id))
    app = create_worker(
        plugin_dir,
        ipc_socket=str(host.socket_path),
        ipc_token=token,
        plugin_data_dir=tmp_path / "plugin-data" / "lifespan_demo",
        sandbox_dir=tmp_path / "sandbox" / "lifespan_demo",
    )
    with TestClient(app) as client:
        assert client.get("/__health").json()["status"] == "ok"
    assert closed == ["lifespan_demo"]
