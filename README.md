# Notify Router

Notify Router is a self-hosted notification and plugin service compatible with the public
NotifyHub API and data layout. It includes a responsive management console,
durable SQLite delivery queue, retries, templates, plugins, and native
Enterprise WeChat channels with a configurable API server.

Supported notification sources include generic HTTP calls, Emby, PVE/Gotify,
Watchtower, Uptime Kuma, VoHive, DSM, and existing NotifyHub plugins.

## Install

Requirements: Docker Engine with Docker Compose v2.

```bash
cp .env.example .env
```

The first login is `admin / password`. Change it immediately from
“系统设置 → 修改密码”; the new password is stored in the persistent `data/conf`
directory and takes effect without restarting the container. For a fully
automated deployment, set `NH_PASSWORD` to another value before starting.
`SESSION_SECRET` is optional; when omitted, Notify creates a persistent signing
secret after the first password change.

Then start the pinned release:

```bash
docker compose pull
docker compose up -d
```

The console listens on `http://127.0.0.1:5401` by default. Set
`NOTIFY_BIND=0.0.0.0` only when a firewall or trusted LAN protects the port.
For public access, keep the loopback binding and publish it through an HTTPS
reverse proxy, then set `COOKIE_SECURE=1`.

To build the source instead of pulling the release image:

```bash
docker compose up -d --build
```

## Configuration and security

- `NH_USER` and `NH_PASSWORD` provide the initial management-console credentials.
- After a password change, the hashed password and (when needed) session signing
  secret are stored under `data/conf/security.json` with mode `0600`.
- `NOTIFY_API_TOKEN` optionally protects notification endpoints with
  `Authorization: Bearer <token>`. Leave it empty only for legacy callers that
  cannot add headers.
- Access logs are disabled by default because legacy GET requests may contain
  notification text in the URL.
- Authenticated management APIs return saved configuration values in plaintext.
  The management console also displays API keys, tokens, passwords, webhook
  URLs, and application secrets as plaintext. Restrict console access to trusted
  administrators and always publish it through HTTPS.

Runtime data is stored only in `./data`. Images and source archives do not
contain channels, routes, tokens, phone numbers, or notification history.

The first start includes four built-in Emby templates (playback start/stop and
movie/series library additions), plus PVE and Watchtower templates. Existing
template files are left unchanged on later starts, so user edits and deletions
are preserved.

When creating a template, the event type field lists all registered Emby, PVE,
and Watchtower event types with Chinese labels. Select “自定义事件类型” for
other integrations.

## Backups and retention

When the delivery queue is idle, the service creates one SQLite-consistent
archive per day under `data/backups`. It keeps seven daily copies plus one copy
from each of the previous four weeks. Each archive contains:

- `db/main.db`
- `conf/config.json`
- `conf/notify_template.json`
- `conf/appearance.json` and the referenced files under `backgrounds/`

Instance appearance is stored in `data/conf/appearance.json` and
`data/backgrounds`. Daily backups include it; the console's JSON configuration
import and export intentionally exclude appearance settings and binary images.

The console's `record_retention_days` setting removes older completed delivery
history only after the daily backup succeeds. Pending and retrying deliveries
are never pruned.

Restore a backup:

```bash
docker compose down
mv data data.before-restore
mkdir data
tar -xzf data.before-restore/backups/notify-router-YYYY-MM-DD.tar.gz -C data
docker compose up -d
```

## Upgrade and rollback

Change `NOTIFY_VERSION` in `.env`, then run:

```bash
docker compose pull
docker compose up -d
```

Rollback uses the same commands with the previous version number. Back up the
`data` directory before migrations or major upgrades. Before applying any
SQLite schema migration during an upgrade, the service acquires a migration lock
and uses SQLite's Online Backup API to write a mode-`0600` snapshot under
`data/db/main.db.backup-v*`, restoring it automatically if migration fails so
pending deliveries are never lost.

## Health check

```bash
curl http://127.0.0.1:5401/healthz
```

The Docker image contains the same health check. Uptime Kuma can monitor this
endpoint directly.

## Existing NotifyHub migration

The project can read the existing `/data/conf`, `/data/db/main.db`, and
`/data/plugins` layout. See [COMPATIBILITY.md](COMPATIBILITY.md) for the exact
contract and use the scripts under `scripts/` to validate or copy legacy data.

## Optional plugins

Sanitized optional plugins are provided under `plugins/`. They contain no
runtime configuration or credentials. On Notify Router 0.4.0 and later, open
**插件管理 → 插件源** and add:

```text
https://raw.githubusercontent.com/anlostyle/notify-router/master/plugin-store.json
```

The admin plugin store can then install new plugins and update existing ones.
Since 0.5.0, every third-party plugin runs in an isolated worker process. Store
changes hot-switch only the affected plugin, keep the router online, and roll
back automatically if the candidate fails its startup check. Plugin dependencies
live under `/data/plugin-runtime/<plugin-id>` and mutable state lives under
`/data/plugin-data/<plugin-id>`.

Since 0.6.21, plugin HTTP routes under `/api/plugins/<plugin-id>/` require a
management-console login (session cookie or HTTP Basic). A plugin opts paths
out of that check by listing them in its manifest, for example
`"public_paths": ["chat", "shortcut", "hooks/*"]` (shell-style patterns,
relative to the plugin root). Without the field only `chat`, the Enterprise
WeChat callback that verifies its own signature, is public. Plugin pages opened
from the console keep working because they carry the console session. Plugin
workers do not receive `NH_PASSWORD`, `SESSION_SECRET`, `NOTIFY_API_TOKEN` or
the console session cookie.

In 0.7 and later, plugin workers communicate with the host over a restricted
Unix Domain Socket (UDS) IPC channel instead of opening the main SQLite
database directly or receiving channel secrets. Each worker's `WORKDIR` is
isolated under `/data/plugin-sandbox/<plugin-id>` (with automatic one-time
migration from legacy `conf/<plugin-id>`), and the supervisor runs health checks
with automatic restart backoff, crash circuit breaking, and health status
reporting in `/api/admin/plugins`. Plugin store catalogs using
`schema_version: 1` also support optional `sha256`, `content_sha256`, and
`min_core_version` fields; set `PLUGIN_STORE_REQUIRE_SHA256=1` to reject
sources without integrity digests.

Manual installation remains available:

```bash
mkdir -p data/plugins
cp -R plugins/* data/plugins/
docker compose restart
```

Open the plugin settings page after restart and enter your own service URLs,
API keys, Enterprise WeChat credentials, routes, and keywords. See
[`plugins/README.md`](plugins/README.md) for the included plugins and required
configuration.

### Shared plugin worker pool (`PLUGIN_WORKER_MODE`)

By default (`PLUGIN_WORKER_MODE=isolated`) every third-party plugin keeps its
own worker process. Setting `PLUGIN_WORKER_MODE=shared` runs dependency-free,
trusted plugins together in one supervised pool worker (`shared-default`) to save
memory. Placement per plugin is decided in this order:

1. `config.json` → `app.plugin_worker_overrides` (`{"<plugin id>": "isolated" | "shared"}`);
2. `manifest.json` `"worker": "isolated"` (a manifest can only opt *out* of the pool);
3. a non-empty `requirements.txt` → isolated automatically;
4. the global `PLUGIN_WORKER_MODE` (invalid values fall back to `isolated`).

Plugins whose `plugin_id`, manifest `id`, or import package name collide with an
earlier pool member (directory-name order) fall back to an isolated worker. The
pool keeps the same isolation guarantees: no console/API secrets in its
environment, one IPC token per plugin passed only via environment, session
cookies stripped by the proxy. Updating a pooled plugin starts a candidate pool,
switches over blue/green and rolls back if the target plugin fails to load.
If the pool crashes `PLUGIN_POOL_DEGRADE_AFTER` times (default `2`) within
`PLUGIN_CIRCUIT_WINDOW`, all its plugins are split back into isolated workers so
a faulty plugin trips its own circuit breaker. `GET /api/admin/plugins` reports
`worker_mode` and `pool_id` for each plugin.

## Platform domains

The 0.6 architecture keeps one deployable container while separating product
domains internally. Notification delivery remains compatible with the original
API. Monitoring owns normalized health state and incidents; Tasks owns schedules
and run history; Marketplace owns plugin distribution; the worker runtime is a
shared core capability. Manifest schema v2 lets plugins declare capabilities
such as `monitor.provider`, `task.handler`, `notify.action`, and
`integration.provider` so features can appear in the appropriate center instead
of being grouped only by installation package.

## Management console frontend

The web management console under `src/notifyhub/static/` uses zero-build native ES Modules (`<script type="module" src="/static/app.js">`):

- `app.js`: application entry point, global event delegation, authentication/theme wiring, and page registration.
- `js/core/`: shared runtime modules (`api.js`, `appearance.js`, `constants.js`, `dom.js`, `navigation.js`, `state.js`).
- `js/components/`: reusable UI primitives (`cards.js`, `delivery_detail.js`, `forms.js`, `modal.js`, `toast.js`).
- `js/pages/`: 10 domain page modules (`dashboard.js`, `channels.js`, `routes.js`, `templates.js`, `monitors.js`, `tasks.js`, `plugins.js`, `deliveries.js`, `logs.js`, `settings.js`).

Static assets under `/static/` are served with `Cache-Control: no-cache` while preserving `ETag` / `304 Not Modified` conditional negotiation (and `Cache-Control: no-store` on `/`), so updated ESM modules take effect immediately after upgrades without stale browser caches. On the `#plugins` page, installed plugin cards and the plugin logs modal render the supervisor's four health states (`healthy` / 运行中, `restarting` / 重启中, `crashed` / 已熔断, `stopped` / 已停止), `restart_count` tags, and `last_error` diagnostic summaries.

## Development

```bash
uv sync --extra test
uv run pytest
```
