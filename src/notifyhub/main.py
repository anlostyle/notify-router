import os
import sys
from pathlib import Path

import uvicorn

from .app_factory import LOG_BUFFER, MemoryLogHandler, create_app, logger
from .auth import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USER,
    DEFAULT_PUBLIC_PLUGIN_PATHS,
    LoginRequest,
    PASSWORD_HASH_ITERATIONS,
    PasswordChangeRequest,
    SESSION_COOKIE,
    api_auth,
    hash_password as _hash_password,
    security,
    verify_password as _verify_password,
)
from .routers.admin import TestNotification, _restart_process
from .routers.ingest import (
    LEGACY_COVER_URL,
    NotifyRequest,
    active_route as _ingest_active_route,
    classify_pve_status,
    enqueue as _ingest_enqueue,
    enqueue_event as _ingest_enqueue_event,
    notify_error,
)
from .routers.plugins import PluginInstallRequest, PluginSourcesRequest, PluginTestRequest, plugin_sources_from_store
from .routers.system import STATIC_DIR, index_html as _index_html
from .store import enabled

DATA_DIR = Path(os.environ.get("WORKDIR", "/data"))
os.environ.setdefault("WORKDIR", str(DATA_DIR))

app = create_app(DATA_DIR, module_ref=sys.modules[__name__])
_ctx = app.state.ctx
lifespan = app.router.lifespan_context

store = _ctx._store
worker = _ctx._worker
plugin_store = _ctx._plugin_store
plugin_supervisor = _ctx._plugin_supervisor
builtin_plugin_manifests = _ctx._builtin_plugin_manifests

LOGIN_FAILURES = _ctx.auth.login_failures
LOGIN_LOCK = _ctx.auth.login_lock
SECURITY_LOCK = _ctx.auth.security_lock
admin_auth = _ctx.auth.admin_auth


def _security_path():
    return _ctx.auth.security_path()


def _read_security():
    return _ctx.auth.read_security()


def _save_security(value):
    return _ctx.auth.save_security(value)


def _admin_user():
    return _ctx.auth.admin_user()


def _admin_password():
    return _ctx.auth.admin_password()


def _password_change_required():
    return _ctx.auth.password_change_required()


def _session_version():
    return _ctx.auth.session_version()


def _session_signing_key():
    return _ctx.auth.session_signing_key()


def _persist_admin_password(password):
    return _ctx.auth.persist_admin_password(password)


def _valid_admin(username, password):
    return _ctx.auth.valid_admin(username, password)


def _login_blocked(client):
    return _ctx.auth.login_blocked(client)


def _login_failed(client):
    return _ctx.auth.login_failed(client)


def _login_succeeded(client):
    return _ctx.auth.login_succeeded(client)


def _session_token(username, expires=None):
    return _ctx.auth.session_token(username, expires)


def _valid_session(token):
    return _ctx.auth.valid_session(token)


def _plugin_path_public(plugin_id, path):
    return _ctx.auth.plugin_path_public(_ctx.plugin_supervisor, plugin_id, path)


def _request_is_admin(request):
    return _ctx.auth.request_is_admin(request)


def active_route(route_id):
    return _ingest_active_route(_ctx.store, route_id)


def enqueue(payload):
    return _ingest_enqueue(_ctx.store, payload)


def enqueue_event(route_id, event, template_type, context, message, push_img_url=None, push_link_url=None, fallback_img_url=None):
    return _ingest_enqueue_event(
        _ctx.store,
        route_id,
        event,
        template_type,
        context,
        message,
        push_img_url=push_img_url,
        push_link_url=push_link_url,
        fallback_img_url=fallback_img_url,
    )


def _plugin_sources():
    return plugin_sources_from_store(_ctx.store)


def _all_plugin_manifests():
    return _ctx.all_plugin_manifests()


def main():
    """启动 Uvicorn HTTP 服务。"""
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5400")),
        access_log=enabled(os.environ.get("ACCESS_LOG", "0")),
    )


if __name__ == "__main__":
    main()
