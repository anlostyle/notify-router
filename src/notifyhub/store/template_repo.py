"""通知模板 `notify_template.json` 分域仓储。"""

import json
import threading
from pathlib import Path

from jinja2 import meta

from .common import _jinja, _name_list, atomic_write_json_with_backup, default_templates


class TemplateRepo:
    """负责通知模板的初始化、Jinja2 语法校验、原子保存与事件渲染。"""

    def __init__(self, templates_path: Path, lock=None):
        self.templates_path = Path(templates_path)
        self._lock = lock or threading.Lock()

    def prepare(self):
        """确保 `notify_template.json` 存在并保持 `0o600` 权限。"""
        self.templates_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.templates_path.exists():
            self.templates_path.write_text(
                json.dumps({"template": default_templates()}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        self.templates_path.chmod(0o600)

    @property
    def templates(self):
        """加锁读取模板列表。"""
        with self._lock:
            return json.loads(self.templates_path.read_text(encoding="utf-8")).get("template", [])

    def save(self, payload):
        """校验后加锁原子保存模板并生成 `.json.bak` 备份。"""
        self.validate_templates(payload)
        with self._lock:
            atomic_write_json_with_backup(self.templates_path, payload)

    @classmethod
    def validate_templates(cls, payload):
        """校验模板容器结构与模板名称唯一性。"""
        if not isinstance(payload, dict) or not isinstance(payload.get("template"), list):
            raise ValueError("templates must contain a template list")
        names = [x.get("name") for x in payload["template"] if isinstance(x, dict)]
        if len(names) != len(payload["template"]) or None in names or len(names) != len(set(names)):
            raise ValueError("template names must be present and unique")
        for template in payload["template"]:
            cls.validate_template(template)
        return True

    @staticmethod
    def validate_template(template):
        """使用 Jinja2 沙箱解析器校验单个模板标题与正文语法。"""
        if not isinstance(template, dict):
            raise ValueError("each template must be an object")
        for field in ("title", "content"):
            source = str(template.get(field) or "")
            try:
                parsed = _jinja.parse(source)
            except Exception as exc:
                raise ValueError(
                    f"template {template.get('name') or 'unnamed'} {field} has invalid Jinja syntax: {exc}"
                ) from exc
            # 仅检查语法，允许模板中引用插件动态注入的变量名。
            meta.find_undeclared_variables(parsed)
        return True

    def render_event(self, route, template_type, context):
        """根据路由绑定的模板名称和事件类型渲染标题与正文。"""
        bound = set(_name_list(route.get("bind_template")))
        template = next(
            (x for x in self.templates if x.get("type") == template_type and x.get("name") in bound),
            None,
        )
        if not template:
            raise ValueError(f"route has no bound template for {template_type}")
        return (
            _jinja.from_string(str(template.get("title") or "")).render(context),
            _jinja.from_string(str(template.get("content") or "")).render(context),
        )
