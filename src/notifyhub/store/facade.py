"""Store 门面类：组合各分域仓储并保持对既有接口 100% 向后兼容。"""

import threading
from pathlib import Path

from .appearance_repo import AppearanceRepo
from .config_repo import ConfigRepo
from .db import connect as db_connect
from .db import prepare_db
from .delivery_repo import DeliveryRepo
from .maintenance import MaintenanceService
from .platform_repo import PlatformRepo
from .plugin_repo import PluginRepo
from .template_repo import TemplateRepo


class Store:
    """面向 Notify Router 的统一持久化门面，内部委托至各分域仓储实现。"""

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.conf_dir = self.data_dir / "conf"
        self.db_dir = self.data_dir / "db"
        self.plugins_dir = self.data_dir / "plugins"
        self.backgrounds_dir = self.data_dir / "backgrounds"
        self.config_path = self.conf_dir / "config.json"
        self.templates_path = self.conf_dir / "notify_template.json"
        self.appearance_path = self.conf_dir / "appearance.json"
        self.db_path = self.db_dir / "main.db"
        self._config_lock = threading.Lock()
        self.on_enqueue = None
        self._appearance_lock = threading.RLock()

        self._config_repo = ConfigRepo(self.config_path, lock=self._config_lock)
        self._template_repo = TemplateRepo(self.templates_path, lock=self._config_lock)
        self._appearance_repo = AppearanceRepo(
            self.appearance_path, self.backgrounds_dir, lock=self._appearance_lock
        )
        self._delivery_repo = DeliveryRepo(
            connect=lambda: self.connect(),
            get_route=self.route,
            get_channel=self.channel,
            get_on_enqueue=lambda: self.on_enqueue,
        )
        self._platform_repo = PlatformRepo(connect=lambda: self.connect())
        self._plugin_repo = PluginRepo(connect=lambda: self.connect())
        self._maintenance = MaintenanceService(
            data_dir=self.data_dir,
            backgrounds_dir=self.backgrounds_dir,
            config_path=self.config_path,
            templates_path=self.templates_path,
            appearance_path=self.appearance_path,
            connect=lambda: self.connect(),
            get_config=lambda: self.config,
            get_appearance=lambda: self.appearance,
        )

        self._prepare_files()
        self._prepare_db()

    def _prepare_files(self):
        self.conf_dir.mkdir(parents=True, exist_ok=True)
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.backgrounds_dir.mkdir(parents=True, exist_ok=True)
        self._config_repo.prepare()
        self._template_repo.prepare()

    def connect(self):
        return db_connect(self.db_path)

    def _prepare_db(self):
        prepare_db(self.db_path)

    # --- 维护与备份 ---

    def maintain(self, now=None):
        return self._maintenance.maintain(now=now)

    def _daily_backup(self, today=None):
        return self._maintenance.daily_backup(today=today)

    @staticmethod
    def _prune_backups(backup_dir):
        return MaintenanceService.prune_backups(Path(backup_dir))

    # --- 主配置 ---

    @property
    def config(self):
        return self._config_repo.config

    def save_config(self, config):
        return self._config_repo.save(config)

    @staticmethod
    def validate_config(config):
        return ConfigRepo.validate(config)

    @property
    def channels(self):
        return self._config_repo.channels

    @property
    def routes(self):
        return self._config_repo.routes

    @property
    def site_url(self):
        return self._config_repo.site_url

    def channel(self, name):
        return self._config_repo.channel(name)

    def route(self, route_id):
        return self._config_repo.route(route_id)

    # --- 通知模板 ---

    @property
    def templates(self):
        return self._template_repo.templates

    def save_templates(self, payload):
        return self._template_repo.save(payload)

    @classmethod
    def validate_templates(cls, payload):
        return TemplateRepo.validate_templates(payload)

    @staticmethod
    def validate_template(template):
        return TemplateRepo.validate_template(template)

    def render_event(self, route, template_type, context):
        return self._template_repo.render_event(route, template_type, context)

    # --- 实例外观与背景图库 ---

    @staticmethod
    def _appearance_number(value, default):
        return AppearanceRepo.appearance_number(value, default)

    @staticmethod
    def _appearance_remote_url(value):
        return AppearanceRepo.appearance_remote_url(value)

    @property
    def appearance(self):
        return self._appearance_repo.appearance

    def _write_appearance(self, values):
        return self._appearance_repo._write_appearance(values)

    def save_appearance(self, payload):
        return self._appearance_repo.save(payload)

    @staticmethod
    def _image_extension(content):
        return AppearanceRepo.image_extension(content)

    def save_appearance_background(self, content):
        return self._appearance_repo.save_background(content)

    def delete_appearance_background(self, filename):
        return self._appearance_repo.delete_background(filename)

    def appearance_background_path(self, filename):
        return self._appearance_repo.background_path(filename)

    # --- 投递队列与历史台账 ---

    def enqueue_router(self, route_id, title, content, push_img_url=None, push_link_url=None):
        return self._delivery_repo.enqueue_router(
            route_id, title, content, push_img_url=push_img_url, push_link_url=push_link_url
        )

    def enqueue_channel(self, channel_name, title, content, push_img_url=None, push_link_url=None):
        return self._delivery_repo.enqueue_channel(
            channel_name, title, content, push_img_url=push_img_url, push_link_url=push_link_url
        )

    def _enqueue(self, route_id, route_name, channel_names, title, content, push_img_url, push_link_url):
        return self._delivery_repo._enqueue(
            route_id, route_name, channel_names, title, content, push_img_url, push_link_url
        )

    def claim_delivery(self):
        return self._delivery_repo.claim_delivery()

    def complete_delivery(self, item):
        return self._delivery_repo.complete_delivery(item)

    def fail_delivery(self, item, error):
        return self._delivery_repo.fail_delivery(item, error)

    def _record(self, db, item, status, now):
        return self._delivery_repo._record(db, item, status, now)

    def _finish_outbox(self, db, outbox_id, now):
        return self._delivery_repo._finish_outbox(db, outbox_id, now)

    def recent_records(self, limit=100):
        return self._delivery_repo.recent_records(limit=limit)

    def dashboard_stats(self, days=14):
        return self._delivery_repo.dashboard_stats(days=days)

    def delivery_status(
        self,
        limit=100,
        status=None,
        route_id=None,
        channel_name=None,
        error=None,
        date_from=None,
        date_to=None,
    ):
        return self._delivery_repo.delivery_status(
            limit=limit,
            status=status,
            route_id=route_id,
            channel_name=channel_name,
            error=error,
            date_from=date_from,
            date_to=date_to,
        )

    def retry_failed(self, delivery_id):
        return self._delivery_repo.retry_failed(delivery_id)

    # --- 平台监控、事件与定时任务 ---

    def record_event(self, domain, source, event_type, entity_key, severity, title, summary, status="open"):
        return self._platform_repo.record_event(
            domain, source, event_type, entity_key, severity, title, summary, status=status
        )

    def update_monitor(self, provider, entity_key, name, category, status, summary="", metadata=None):
        return self._platform_repo.update_monitor(
            provider, entity_key, name, category, status, summary=summary, metadata=metadata
        )

    def list_monitors(self):
        return self._platform_repo.list_monitors()

    def list_events(self, domain=None, limit=100):
        return self._platform_repo.list_events(domain=domain, limit=limit)

    def register_task(self, task_id, plugin_id, name, category, schedule, enabled_value=True):
        return self._platform_repo.register_task(
            task_id, plugin_id, name, category, schedule, enabled_value=enabled_value
        )

    def prune_plugin_tasks(self, plugin_id, active_task_ids):
        return self._platform_repo.prune_plugin_tasks(plugin_id, active_task_ids)

    def start_task_run(self, task_id):
        return self._platform_repo.start_task_run(task_id)

    def finish_task_run(self, task_id, run_id, started, error=None):
        return self._platform_repo.finish_task_run(task_id, run_id, started, error=error)

    def list_tasks(self):
        return self._platform_repo.list_tasks()

    def list_task_runs(self, limit=100):
        return self._platform_repo.list_task_runs(limit=limit)

    # --- 插件配置表 ---

    def get_plugin_data(self, plugin_id):
        return self._plugin_repo.get_plugin_data(plugin_id)

    def get_plugin_config(self, plugin_id):
        return self._plugin_repo.get_plugin_config(plugin_id)

    def save_plugin_config(self, plugin_id, plugin_name, config, status=1):
        return self._plugin_repo.save_plugin_config(plugin_id, plugin_name, config, status=status)

    def list_plugin_configs(self):
        return self._plugin_repo.list_plugin_configs()

    @staticmethod
    def validate_plugin_configs(configs):
        return PluginRepo.validate_plugin_configs(configs)

    def save_plugin_configs(self, configs):
        return self._plugin_repo.save_plugin_configs(configs)
