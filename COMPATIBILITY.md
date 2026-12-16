# Compatibility contract

This project is independently implemented from the public API documentation, the public plugin-development guide, and observed data formats. The upstream repository does not publish the application core or a license for it, so no upstream core code is copied.

## Data volume

- `/data/conf/config.json`: top-level `app`, `channels`, and `routes` objects.
- `/data/conf/notify_template.json`: top-level `template` array.
- `/data/db/main.db`: existing `cache`, `notify_daily_summary`, `notify_records`, and `plugins` tables are preserved.
- `/data/plugins/<plugin_id>`: unchanged plugin directory layout.

## Plugin Python surface

- `notifyhub.plugins.utils.get_plugin_data/get_plugin_config`
- `notifyhub.plugins.common.after_setup`
- `notifyhub.controller.server.Server/server`
- `notifyhub.controller.schedule.register_cron_job`
- `notifyhub.common.response.data_to_json/json_with_status/json_500`
- `notifyhub.plugins.components.qywx_Crypt.WXBizMsgCrypt`
- automatic discovery of FastAPI `APIRouter` objects whose variable names end in `router`
- plugin frontend files under `/api/plugins/<plugin_id>/frontend`

## Delivery semantics

Requests are committed to SQLite before the API returns. Channel delivery happens from a durable outbox, with bounded retries and a permanent failure record. Existing `notify_records` and `notify_daily_summary` rows continue to be populated.

The generic `/api/service/notify` endpoint accepts `route_id`, `title`, `content`, and optional link/image fields from either a JSON POST body or URL query parameters. When both are present, JSON body values take precedence and query parameters fill missing fields. This supports webhook callers such as Flowlink that use URLs in the following form:

```text
/api/service/notify?route_id=route_id&title={title}&content={content}
```

URL callers should encode a real line break as `%0A`, not a literal `\\n`
(`%5Cn`). For labelled line-oriented payloads, Notify Router also accepts the
common double-escaped form and decodes it before delivery.

## Native service endpoints

- Emby: `/api/service/emby/notify/{route_id}`
- PVE/Gotify: `/api/service/pve/notify/{route_id}/message`
- Watchtower/Shoutrrr: `/api/service/watchtower/notify/{route_id}`
- Built-in enterprise WeChat callbacks: `/api/plugins/chatbot/chat` and `/api/plugins/qywx_receive/verify`

All three service adapters select the route's existing bound Jinja template and enqueue the rendered result through the same durable delivery path.

### Built-in template pack

The bundled Emby, PVE, and Watchtower templates are stored in
`src/notifyhub/emby_templates.json`. A fresh data volume is seeded with the
pack automatically. An existing `notify_template.json` is left unchanged on
startup, including templates an administrator has edited or deleted.

The built-in Emby pack covers playback start/stop and movie/series library additions. PVE backup/pruning/garbage-collection and Watchtower update/error/start events are also included.

The template editor exposes all registered native event type values with
Chinese labels and accepts custom event type values for other integrations.

Configure Emby to POST its webhook JSON to:

```text
/api/service/emby/notify/<route_id>?emby_url=https://your-emby.example
```

The route must bind the corresponding `emby_*` templates. `emby_url` is used to generate the media image and Emby item link; an explicit `push_link_url` in the JSON body still takes precedence.

## 0.7.x architecture upgrade contracts

### SQLite versioned migrations & `plugins.config` JSON storage

- Schema evolution is tracked via both the `schema_migrations` table and `PRAGMA user_version` (`v1` is the `0.6.x` baseline; `v2` upgrades `plugins.config` from `VARCHAR(255)` / Python `repr()` literals to `TEXT NOT NULL` standard JSON).
- Mutating migrations acquire a cross-process file lock (`db/.main.db.migrate.lock`) and create an atomic SQLite Online Backup snapshot (`db/main.db.backup-v<from>-to-v<to>-<stamp>`, mode `0600`, retaining the latest 5 copies) beforehand, automatically restoring from that backup if any migration step fails.
- Legacy `ast.literal_eval` read fallback remains preserved; unparseable or non-dict legacy `plugins.config` values are preserved losslessly as `{"_legacy_raw": "..."}` with warning logs.
- Existing `/data/conf/config.json`, `/data/conf/notify_template.json`, `/data/conf/appearance.json`, and `/data/plugins/<plugin_id>` remain compatible.
- `v3` (`task_runs_started_at_index`) is an additive, idempotent migration that only creates `idx_task_runs_started_at ON task_runs(started_at)`; no table or row is rewritten. It goes through the same lock + online backup flow (`main.db.backup-v<from>-to-v3-<stamp>`), so a `0.6.x` database upgrades directly `v1 -> v3` and a `0.7.0` database `v2 -> v3`.

### `task_runs` retention (daily maintenance)

- The daily maintenance job (`Store.maintain()`) now prunes `task_runs` in short batched transactions (at most 5000 rows per batch) and reports the deleted count as `task_runs` in its result.
- Optional `config.json` keys under `app` (absent keys use defaults; invalid values fall back to defaults; out-of-range values are clamped):
  - `task_run_retention_days`: default `14`, range `1..365` — runs whose `started_at` is older are deleted.
  - `task_run_max_per_task`: default `500`, range `50..50000` — per `task_id`, only the newest N runs are kept.
- Runs still in `running` status more than 1 day after `started_at` are marked `failed` with `error = 'interrupted or timed out'` and `finished_at` set to the maintenance time.
- After pruning, maintenance runs `PRAGMA optimize` and, only when the database uses `auto_vacuum = INCREMENTAL`, `PRAGMA incremental_vacuum(2000)`. A blocking full `VACUUM` is never run automatically.
- Maintenance and daily backups finish with `gc.collect()` plus `malloc_trim(0)` on glibc (silently skipped on macOS/musl). The container image sets `MALLOC_ARENA_MAX=2`.

### Host IPC connection model

- The host IPC server uses a bounded thread pool (default 24 workers, override via `NOTIFY_PLUGIN_IPC_MAX_WORKERS`) and HTTP/1.1 keep-alive with a 15 s socket idle timeout; connections beyond capacity are closed instead of spawning unbounded threads. Once in-flight connections reach half of the worker count, responses carry `Connection: close` so idle keep-alive connections cannot starve new ones.
- Worker-side `IPCStoreClient` reuses one keep-alive `httpx.Client` (`max_connections=2`, `max_keepalive_connections=2`, `keepalive_expiry=10s`; closed in worker lifespan shutdown; keep-alive equals the connection cap on purpose, because httpcore 1.0.x could otherwise close a surplus "idle" connection that was already assigned to another thread and leave that request hanging until `ReadTimeout`). Only idempotent `GET`/`PUT` calls are retried once on a fresh connection after a dropped keep-alive connection; `POST` (notifications, events, task runs) is never retried automatically.

### Gradual Host UDS IPC & worker sandbox isolation

- Third-party plugin workers communicate with the host over a dedicated thread-backed Unix Domain Socket (`host-ipc.sock`, mode `0600`) authenticated with a per-worker `X-Plugin-Token` bound to the plugin identity.
- Workers no longer open direct SQLite `Store` connections or receive channel secrets (`channels` queries are sanitized to `name`, `type`, and `enabled`; `PRIVATE_ENV` variables and console session cookies remain stripped).
- Existing Plugin Python surface (`Server/server`, `get_plugin_data/get_plugin_config`, `after_setup`, `register_cron_job`, `WXBizMsgCrypt`, and `sdk`) remains unchanged.
- Worker `WORKDIR` points to `/data/plugin-sandbox/<plugin_id>` (mode `0700`) with a one-time idempotent migration of legacy `/data/conf/<plugin_id>`, while `PLUGIN_DATA_DIR` remains `/data/plugin-data/<plugin_id>`.
- Hot reload uses graceful scheduler pause/resume (`/__deactivate` / `/__reactivate`) instead of `SIGSTOP`/`SIGCONT`, backed by a watchdog with exponential backoff and a circuit breaker (`health_status`, `restart_count`, `last_error`, exposed via `GET /api/admin/plugins`).

### Shared plugin worker pool (opt-in)

- `PLUGIN_WORKER_MODE` defaults to `isolated`; behaviour is unchanged unless it is explicitly set to `shared`. Invalid values log a warning and fall back to `isolated`.
- Placement priority: runtime forced isolation after pool crash-loop degrade > `config.json` `app.plugin_worker_overrides` (keyed by plugin directory id or manifest id) > `manifest.json` `"worker": "isolated"` > non-empty `requirements.txt` (any non-comment line) > `PLUGIN_WORKER_MODE`. A manifest value of `"shared"` is ignored (no self-escalation).
- Pool members with overlapping `plugin_id` / manifest `id` / import package name: the first in directory-name order stays pooled, later ones run isolated with a warning.
- The pool worker runs `python -m notifyhub.plugin_worker --socket … --pool-config <socket_dir>/pool-<pool_id>-<nonce>.json`; the config file is `0600`, contains no tokens and is removed when the pool stops. Per-plugin IPC tokens are passed only via `NOTIFY_PLUGIN_POOL_TOKENS_JSON` (popped by the worker on start). `NH_PASSWORD`, `NH_USER`, `SESSION_SECRET`, `NOTIFY_API_TOKEN`, `NOTIFY_PLUGIN_IPC_TOKEN`, `PLUGIN_ID` and `PLUGIN_DATA_DIR` are not inherited. Pool `WORKDIR` is `/data/plugin-pool-sandbox/<pool_id>` (mode `0700`) containing only per-plugin `conf/<id>` and `plugin-data/<id>` links.
- Blue/green reload: candidate pool → deactivate old pool members → activate candidate members → swap → terminate old pool and revoke its tokens by value (tokens of the new pool for the same `plugin_id` stay valid). If the target plugin (or any previously running member) fails to load or activate, the old pool is reactivated and the error propagates so the plugin store rolls back the directory.
- `stop(plugin_id)` for a pooled plugin deactivates only that plugin (routes return `503`, jobs paused) and revokes its token; the pool is rebuilt without it once its directory is removed (uninstall), and terminated when no running members remain.
- Pool watchdog: process exit or repeated `/__health` failures restart the pool with exponential backoff; `PLUGIN_POOL_DEGRADE_AFTER` (default `2`) crashes within `PLUGIN_CIRCUIT_WINDOW` split all members into isolated workers for the rest of the process lifetime, each with its own circuit breaker.
- Pool logs are split by the `[plugin:<id>] ` prefix; unprefixed lines go to the pool buffer and are copied to every member log with a `[shared] ` marker. `PluginSupervisor.status()` keeps its five fields; `worker_info()` and `GET /api/admin/plugins` add `worker_mode` (`shared` / `isolated`, `builtin` for built-ins) and `pool_id`.
- SDK `record_monitor` / `record_event` resolve the plugin id as explicit argument > current pool plugin context > `PLUGIN_ID` > `"plugin"`.

### Plugin store `schema_version: 1` integrity extensions

- Store entries in `schema_version: 1` support optional `sha256` (archive bytes) and `content_sha256` (deterministic sorted POSIX directory tree hash) fields in 64-character lowercase hex, as well as optional `min_core_version`.
- Declared digests are verified before replacing any installed plugin; archive extraction rejects precompiled Python bytecode (`.pyc`/`.pyo`/`__pycache__`), `.git`, and `plugin_state.json`, and skips `.DS_Store`.
- Legacy third-party sources without hash fields remain installable by default (`integrity_verified: false`), or can be blocked by setting `PLUGIN_STORE_REQUIRE_SHA256=1`.

### Zero-build native ES Modules frontend & plugin health UI

- The management console under `src/notifyhub/static/` is organized as zero-build native ES Modules loaded via `<script type="module" src="/static/app.js"></script>`, split into `js/core/`, `js/components/`, and 10 `js/pages/*.js` domain modules (`dashboard`, `channels`, `routes`, `templates`, `monitors`, `tasks`, `plugins`, `deliveries`, `logs`, `settings`).
- `GET /` serves `index.html` with `Cache-Control: no-store`, while `/static/*` is mounted through `NoCacheStaticFiles` returning `Cache-Control: no-cache` alongside native `ETag` / `304 Not Modified` conditional revalidation so ESM module dependencies stay consistent after upgrades.
- `src/notifyhub/static/js/pages/plugins.js` consumes `health_status`, `restart_count`, and `last_error` from `GET /api/admin/plugins` (falling back to `running` when `health_status` is absent) to render four health/circuit-breaker states (`healthy`, `restarting`, `crashed`, `stopped`), restart count badges, clickable card error summaries, and an error banner in the plugin logs modal.
