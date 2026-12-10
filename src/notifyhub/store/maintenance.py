"""每日一致性备份、轮转清理与历史记录过期淘汰服务。"""

import sqlite3
import tarfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import _appearance_background_re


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

    def maintain(self, now=None):
        """先执行当日全量一致备份，再按保留天数清理历史记录。"""
        now = now or datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        backup = self.daily_backup(now.date())
        try:
            retention_days = int(self._get_config().get("app", {}).get("record_retention_days", 90))
        except (TypeError, ValueError):
            retention_days = 90
        retention_days = max(1, min(retention_days, 3650))
        cutoff = (now - timedelta(days=retention_days)).isoformat(sep=" ", timespec="microseconds")
        with self._connect() as db:
            records = db.execute("DELETE FROM notify_records WHERE created_at < ?", (cutoff,)).rowcount
            outbox = db.execute(
                "DELETE FROM outbox WHERE status IN ('sent','failed') AND updated_at < ?",
                (cutoff,),
            ).rowcount
            summaries = db.execute(
                "DELETE FROM notify_daily_summary WHERE date < ?",
                (cutoff[:10],),
            ).rowcount
            db.execute("PRAGMA optimize")
        return {"backup": str(backup), "records": records, "outbox": outbox, "summaries": summaries}

    def daily_backup(self, today=None):
        """使用 SQLite 在线 backup() 归档数据库、配置与实例背景图，并执行轮转清理。"""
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
