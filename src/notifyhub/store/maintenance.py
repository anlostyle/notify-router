"""每日一致性备份、轮转清理与历史记录过期淘汰服务。"""

import ctypes
import gc
import logging
import sqlite3
import sys
import tarfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import _appearance_background_re

logger = logging.getLogger(__name__)

# task_runs 清理参数：默认值与合法区间
TASK_RUN_RETENTION_DAYS_DEFAULT = 14
TASK_RUN_RETENTION_DAYS_RANGE = (1, 365)
TASK_RUN_MAX_PER_TASK_DEFAULT = 500
TASK_RUN_MAX_PER_TASK_RANGE = (50, 50000)
# 超过该时长仍处于 running 的执行记录视为中断/超时的孤儿记录
TASK_RUN_ORPHAN_AFTER = timedelta(days=1)
TASK_RUN_ORPHAN_ERROR = "interrupted or timed out"
# 分批删除：每批最多行数与批间暂停秒数（短事务，避免长时间持有写锁）
PRUNE_BATCH_SIZE = 5000
PRUNE_BATCH_PAUSE = 0.02
# auto_vacuum=INCREMENTAL 时每次维护最多回收的空闲页数
INCREMENTAL_VACUUM_PAGES = 2000

_malloc_trim = None
_malloc_trim_resolved = False


def _resolve_malloc_trim():
    """仅在 Linux glibc 下解析 `malloc_trim`；macOS / musl 等平台返回 None。"""
    global _malloc_trim, _malloc_trim_resolved
    if not _malloc_trim_resolved:
        _malloc_trim_resolved = True
        if sys.platform.startswith("linux"):
            try:
                _malloc_trim = ctypes.CDLL("libc.so.6").malloc_trim
            except (OSError, AttributeError):
                _malloc_trim = None
    return _malloc_trim


def _release_process_memory():
    """执行一次完整 GC，并在 glibc 下调用 `malloc_trim(0)` 将堆顶空闲页归还操作系统。

    任何平台差异或异常都静默跳过，绝不影响维护主流程。
    """
    try:
        gc.collect()
    except Exception:
        logger.debug("维护后 gc.collect() 执行异常，已忽略", exc_info=True)
    try:
        trim = _resolve_malloc_trim()
        if trim is not None:
            trim(0)
    except (OSError, AttributeError, ValueError, TypeError):
        logger.debug("malloc_trim(0) 不可用，已跳过", exc_info=True)


def _bounded_int(app_config, key, default, bounds):
    """读取整数配置项：非法值回退默认值，越界值收敛到合法区间。"""
    try:
        value = int(app_config.get(key, default))
    except (TypeError, ValueError, AttributeError):
        value = default
    low, high = bounds
    return max(low, min(value, high))


def _ts(value: datetime) -> str:
    """与 `localnow()` 一致的时间字符串格式，确保按字符串比较等价于按时间比较。"""
    return value.isoformat(sep=" ", timespec="microseconds")


class MaintenanceService:
    """负责 SQLite 在线备份归档、7 日+4 周轮转保留与过期记录清理。"""

    def __init__(
        self,
        data_dir: Path,
        backgrounds_dir: Path,
        config_path: Path,
        templates_path: Path,
        appearance_path: Path,
        connect,
        get_config,
        get_appearance,
    ):
        self.data_dir = Path(data_dir)
        self.backgrounds_dir = Path(backgrounds_dir)
        self.config_path = Path(config_path)
        self.templates_path = Path(templates_path)
        self.appearance_path = Path(appearance_path)
        self._connect = connect
        self._get_config = get_config
        self._get_appearance = get_appearance
        self.prune_batch_size = PRUNE_BATCH_SIZE
        self.prune_batch_pause = PRUNE_BATCH_PAUSE

    def _app_config(self):
        try:
            app = (self._get_config() or {}).get("app", {})
        except Exception:
            logger.warning("读取维护配置失败，使用默认保留策略", exc_info=True)
            app = {}
        return app if isinstance(app, dict) else {}

    def maintain(self, now=None):
        """先执行当日全量一致备份，再按保留天数清理历史记录与任务执行记录。"""
        now = now or datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        try:
            backup = self._daily_backup(now.date())
            app = self._app_config()
            retention_days = _bounded_int(app, "record_retention_days", 90, (1, 3650))
            cutoff = _ts(now - timedelta(days=retention_days))
            db = self._connect()
            try:
                with db:
                    records = db.execute("DELETE FROM notify_records WHERE created_at < ?", (cutoff,)).rowcount
                    outbox = db.execute(
                        "DELETE FROM outbox WHERE status IN ('sent','failed') AND updated_at < ?",
                        (cutoff,),
                    ).rowcount
                    summaries = db.execute(
                        "DELETE FROM notify_daily_summary WHERE date < ?",
                        (cutoff[:10],),
                    ).rowcount
            finally:
                db.close()
            task_runs = self._prune_task_runs(now)
            self._optimize_storage()
            return {
                "backup": str(backup),
                "records": records,
                "outbox": outbox,
                "summaries": summaries,
                "task_runs": task_runs,
            }
        finally:
            _release_process_memory()

    def _prune_task_runs(self, now):
        """修正孤儿 running 记录，并按保留天数与单任务条数上限分批清理 `task_runs`。

        返回被删除的行数（孤儿修正只更新状态，不计入删除数）。
        """
        app = self._app_config()
        retention_days = _bounded_int(
            app, "task_run_retention_days", TASK_RUN_RETENTION_DAYS_DEFAULT, TASK_RUN_RETENTION_DAYS_RANGE
        )
        max_per_task = _bounded_int(
            app, "task_run_max_per_task", TASK_RUN_MAX_PER_TASK_DEFAULT, TASK_RUN_MAX_PER_TASK_RANGE
        )
        batch_size = max(1, int(self.prune_batch_size))
        pause = max(0.0, float(self.prune_batch_pause))
        now_text = _ts(now)
        orphan_cutoff = _ts(now - TASK_RUN_ORPHAN_AFTER)
        age_cutoff = _ts(now - timedelta(days=retention_days))

        db = self._connect()
        try:
            with db:
                orphans = db.execute(
                    """UPDATE task_runs SET status='failed', error=?, finished_at=?
                       WHERE status='running' AND started_at < ?""",
                    (TASK_RUN_ORPHAN_ERROR, now_text, orphan_cutoff),
                ).rowcount
            if orphans:
                logger.info("已将 %s 条超时未结束的任务执行记录标记为失败", orphans)

            pruned = 0
            # 第一阶段：按时间保留期分批删除（依赖 idx_task_runs_started_at）
            while True:
                with db:
                    deleted = db.execute(
                        """DELETE FROM task_runs WHERE id IN (
                               SELECT id FROM task_runs WHERE started_at < ? ORDER BY id LIMIT ?
                           )""",
                        (age_cutoff, batch_size),
                    ).rowcount
                pruned += max(0, deleted)
                if deleted < batch_size:
                    break
                if pause:
                    time.sleep(pause)

            # 第二阶段：单任务条数上限兜底。逐个 task_id 借助 idx_task_runs_task_id(task_id, id DESC)
            # 定位保留阈值 cutoff_id，再按 id 升序分批短事务删除更旧的记录，避免全表窗口排序。
            task_ids = [row[0] for row in db.execute("SELECT DISTINCT task_id FROM task_runs").fetchall()]
            for task_id in task_ids:
                row = db.execute(
                    "SELECT id FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (task_id, max_per_task - 1),
                ).fetchone()
                if row is None:
                    continue
                cutoff_id = row[0]
                while True:
                    with db:
                        deleted = db.execute(
                            """DELETE FROM task_runs WHERE id IN (
                                   SELECT id FROM task_runs
                                   WHERE task_id = ? AND id < ?
                                   ORDER BY id ASC
                                   LIMIT ?
                               )""",
                            (task_id, cutoff_id, batch_size),
                        ).rowcount
                    pruned += max(0, deleted)
                    if deleted < batch_size:
                        break
                    if pause:
                        time.sleep(pause)
        finally:
            db.close()
        if pruned:
            logger.info("任务执行记录清理完成，共删除 %s 条", pruned)
        return pruned

    def _optimize_storage(self):
        """执行 `PRAGMA optimize`；仅当库为 INCREMENTAL auto_vacuum 时增量回收空闲页（不跑全量 VACUUM）。"""
        db = self._connect()
        try:
            db.execute("PRAGMA optimize")
            try:
                mode = int(db.execute("PRAGMA auto_vacuum").fetchone()[0])
            except (sqlite3.Error, TypeError, ValueError, IndexError):
                mode = 0
            if mode == 2:
                db.execute(f"PRAGMA incremental_vacuum({INCREMENTAL_VACUUM_PAGES})").fetchall()
        except sqlite3.Error:
            logger.warning("SQLite 维护优化执行失败，已跳过", exc_info=True)
        finally:
            db.close()

    def daily_backup(self, today=None):
        """使用 SQLite 在线 backup() 归档数据库、配置与实例背景图，并执行轮转清理。"""
        try:
            return self._daily_backup(today)
        finally:
            _release_process_memory()

    def _daily_backup(self, today=None):
        today = today or date.today()
        backup_dir = self.data_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"notify-router-{today.isoformat()}.tar.gz"
        if not target.exists():
            database_copy = backup_dir / ".main.db.tmp"
            archive_copy = backup_dir / ".backup.tar.gz.tmp"
            database_copy.unlink(missing_ok=True)
            archive_copy.unlink(missing_ok=True)
            source = self._connect()
            destination = sqlite3.connect(database_copy)
            try:
                source.backup(destination)
            finally:
                destination.close()
                source.close()
            try:
                with tarfile.open(archive_copy, "w:gz", compresslevel=1) as archive:
                    archive.add(database_copy, arcname="db/main.db")
                    archive.add(self.config_path, arcname="conf/config.json")
                    archive.add(self.templates_path, arcname="conf/notify_template.json")
                    if self.appearance_path.exists():
                        archive.add(self.appearance_path, arcname="conf/appearance.json")
                    for background in self._get_appearance().get("appearance_backgrounds", []):
                        match = _appearance_background_re.fullmatch(background)
                        path = self.backgrounds_dir / match.group(1) if match else None
                        if path and path.is_file():
                            archive.add(path, arcname=f"backgrounds/{path.name}")
                archive_copy.replace(target)
                target.chmod(0o600)
            finally:
                database_copy.unlink(missing_ok=True)
                archive_copy.unlink(missing_ok=True)
        self.prune_backups(backup_dir)
        return target

    @staticmethod
    def prune_backups(backup_dir: Path):
        """保留最近 7 天及之后最多 4 个不同 ISO 周的归档备份。"""
        backups = []
        for path in backup_dir.glob("notify-router-????-??-??.tar.gz"):
            try:
                backups.append((date.fromisoformat(path.name[14:24]), path))
            except ValueError:
                continue
        backups.sort(reverse=True)
        keep = {path for _, path in backups[:7]}
        weeks = set()
        for day, path in backups[7:]:
            week = (day.isocalendar().year, day.isocalendar().week)
            if week not in weeks and len(weeks) < 4:
                weeks.add(week)
                keep.add(path)
        for _, path in backups:
            if path not in keep:
                path.unlink()
