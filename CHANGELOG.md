# Changelog

## 0.8.0 - 2026-12-16

### 升级与迁移说明
- 完全向后兼容 `0.7.x` 的 `/data` 目录布局、配置文件、对外 API 与插件隔离基线，默认插件运行模式仍为 `PLUGIN_WORKER_MODE=isolated`（每插件独享 Worker 子进程）。
- 首次启动自动执行 SQLite schema v3 幂等迁移（升级前保留可回滚在线备份）：为 `task_runs(started_at)` 创建索引，并按保留天数（默认 14 天）与单任务上限（默认 200 条）分批清理历史任务执行记录，不触碰待投递与重试消息队列。
- 如需大幅降低多插件场景下的容器内存占用，可在 `.env` 中显式配置 `PLUGIN_WORKER_MODE=shared` 开启插件共享 Worker 进程池；含非空 `requirements.txt` 或在 `manifest.json` 声明 `"worker": "isolated"` 的插件仍会自动独享独立进程，也可通过 `config.json` 的 `app.plugin_worker_overrides` 按插件粒度覆盖。

### 内存瘦身与运行时优化
- **任务台账自动清理与内存回收**：新增 `task_runs` 索引与维护期分批清理策略；Dockerfile 默认注入 `MALLOC_ARENA_MAX=2`，定期维护后在 Linux glibc 下触发 `malloc_trim(0)` 归还空闲堆内存。
- **Host UDS IPC 性能与稳定性**：IPC 服务端改为有界线程池 + HTTP/1.1 Keep-Alive（满载时主动断开空闲长连接防止线程饥饿）；Worker 侧复用连接池并延迟导入 `Store` 模块，同步根治 `httpcore` 1.0.x 并发连接复用偶发 `ReadTimeout`。

### 插件共享 Worker 进程模式（可选）
- **共享池运行时**：支持多零依赖受信任插件同池运行；引入 `PoolIPCRouter`（`ContextVar` 优先 + 24 帧调用栈兜底，拒绝未归属与跨插件越权访问）、按插件独立 IPC 令牌（经 `NOTIFY_PLUGIN_POOL_TOKENS_JSON` 传入并即刻清除，池配置 `0600` 无明文令牌）、`0700` 池沙箱与全池标识符冲突预检。
- **精细隔离与双保险拦截**：支持按插件过滤 `after_setup` 钩子、导入期定时任务预暂停与首次激活精准恢复、停用插件 HTTP 503 与 WebSocket 1013 双层拦截、以及 `[plugin:<id>]` 前缀日志分流与敏感文本脱敏。
- **Supervisor 蓝绿切换与自愈降级**：支持共享池蓝绿热重载（新池验活 → 停用旧池 → 激活新池 → 原子切换 → 按旧令牌值精准吊销，升级失败保持旧池并触发目录回滚）、单插件停用/卸载池重建、以及窗口内连续崩溃达阈值（`PLUGIN_POOL_DEGRADE_AFTER`，默认 2 次）自动将整池拆回独享进程保活；`GET /api/admin/plugins` 新增 `worker_mode` 与 `pool_id` 字段。

## 0.7.0 - 2026-12-12

### 升级与迁移说明
- 保持现有 `/data` 目录结构、`config.json`、`notify_template.json`、`appearance.json` 与对外 Webhook / 管理 API 向后兼容。
- 首次升级启动时自动对 `db/main.db` 执行版本化迁移（`schema_migrations` 表与 `PRAGMA user_version` 升至 v2，`plugins.config` 迁移为标准 JSON 文本）；迁移前通过跨进程文件锁与 SQLite Online Backup 在 `db/` 目录自动生成权限为 `0600` 的可回滚备份（保留最近 5 份），异常旧配置无损保留为 `{"_legacy_raw": "..."}`，待投递与重试队列零丢失，重复启动幂等。
- 第三方插件数据目录自动迁移至受隔离的每插件独立沙箱目录 `/data/plugin-sandbox/<plugin_id>`（`0700`），保留旧 `conf/<plugin_id>` 幂等迁移；如依赖旧版直连主 SQLite 库的非标准插件，需改用官方 SDK / Host UDS IPC 接口。
- 如启用更严格的插件源防篡改策略，可按需配置环境变量 `PLUGIN_STORE_REQUIRE_SHA256=1`。

### 架构与存储
- 拆解核心存储为 `notifyhub.store` 分域仓储包（保留 `Store` 门面兼容），拆解 `main.py` 为应用工厂（`app_factory.py`）、鉴权服务（`auth.py`）与分域路由（`routers/*`）。
- 落地 SQLite 版本化迁移引擎与 `plugins.config` JSON 化，新增 0.6.21 旧版数据卷夹具与零丢数回归基准；修复旧版数据校验工具对标量通道绑定的误报及 PVE 监控自愈匹配边界。

### 插件安全隔离与监管
- 落地渐进式 Host UDS IPC 最小权限隔离（`host-ipc.sock` `0600` + 每 Worker 随机令牌鉴权 `X-Plugin-Token` 与 `IPCStoreClient`），第三方插件 Worker 不再直连主库或直接读取渠道密钥。
- 移除 `SIGSTOP`/`SIGCONT` 信号暂停方式，改为 APScheduler 优雅暂停/恢复与锁保护串行热切换，新增 Watchdog 退避自动重启与熔断机制；`GET /api/admin/plugins` 增量透出 `health_status`、`restart_count` 与 `last_error`。
- 插件商店 `schema_version: 1` 增量支持 `sha256`（归档字节）与 `content_sha256`（确定性目录树哈希）及 `min_core_version`，官方 `plugin-store.json` 固定提交并补齐目录树哈希；归档解压拦截 `.pyc`/`.pyo`/`__pycache__`/`.git`/`plugin_state.json` 并跳过 `.DS_Store`。

### 管理控制台前端与交互
- 零构建重构管理后台为原生 ES Modules（`app.js`、`js/core/*`、`js/components/*`、`js/pages/*` 共 10 个独立页面模块），移除旧单体过渡模块，静态资源启用 `Cache-Control: no-cache` + `ETag`/`304` 协商缓存。
- 插件管理页与插件日志弹窗新增四态健康/熔断徽章（运行中 / 重启中 / 已熔断 / 已停止）、重启计数标签以及 `last_error` 摘要与顶部完整横幅展示。

### 工程化与发版守门
- 完善发版版本/锁文件一致性单测、静态 ESM 依赖图守门、以及 CI 发版前强制校验流程；修复 setuptools `package-data` 递归打包以完整包含嵌套 ESM 前端资产。

## 0.6.21 - 2026-10-10

- 插件接口 `/api/plugins/<插件>/...` 默认需要管理后台登录（会话 Cookie 或 HTTP Basic）。插件可以在 manifest 的 `public_paths` 里声明公开地址；未声明时只有企业微信回调 `chat` 公开。未登录的浏览器打开插件页面会跳回管理后台。
- FlowLink 插件 0.4.1 声明 `chat` 和 `shortcut` 为公开地址，iOS 快捷指令入口不受影响。

## 0.6.20 - 2026-10-10

可靠性：
- 投递线程在数据库短暂报错时自动恢复，不再静默退出；入队和手动重试会立即唤醒线程，不再依赖轮询。
- 消息已发出但写回状态失败时不再重复发送。
- `/healthz` 返回投递线程心跳，线程停止或卡住时返回 503，容器健康检查能发现问题。
- 手动重试失败投递时重新开始完整的重试周期。
- 单个插件的 manifest.json 损坏时跳过该插件，不再阻止服务启动。
- Telegram 消息转义 `<`、`&` 等字符，保留 Telegram 支持的 HTML 标签。

安全：
- 插件 Worker 不再继承 `NH_PASSWORD`、`SESSION_SECRET`、`NOTIFY_API_TOKEN`，插件代理也不再转发管理后台的会话 Cookie。

界面：
- “通知通道”更名为“通知路由”，避免与“通知渠道”混淆。
- 看板：默认密码提示条、累计投递趋势线、无数据时成功率显示“—”、渠道状态面板，最近活动可直接打开详情。
- 渠道卡片按渠道类型显示关键配置，并显示最近投递时间、失败原因和被几个路由使用。
- 模板按来源分组，标题显示中文事件名，内容预览最多三行。
- 投递历史：状态分段切换、路由/渠道下拉筛选、今天/近 7 天/近 30 天快捷范围、手机端筛选可折叠；点整行查看详情，失败投递可在详情里重新发送。
- 接口失败时显示错误状态和“重新加载”，顶栏与侧栏的服务状态改为实时检测。
- 修复手机端表格卡片中多个渠道标签溢出、状态标签被拉满整行的问题。
- 插件页把已加载插件放在最前，没有插件源时只显示一行引导。
- 设置页不再明文显示 GitHub Token。
- 默认密码提醒每个浏览器会话只自动弹出一次。
- 静态资源地址带版本号，升级后浏览器会立即加载新界面。

## 0.6.15 - 2026-09-05

- 将 NS/DF 论坛 RSS 的发布时间从 GMT 转换为北京时间。
- 让 Emby 内置模板、前端实时预览和实际通知使用同一份可编辑模板。

## 0.6.14 - 2026-09-01

- 初始化插件 Worker 日志处理器，确保插件业务 INFO 日志进入插件日志面板。
- 保持插件通知测试能力在持久化插件目录升级后可用。

## 0.6.13 - 2026-09-01

- 独立展示插件使用说明与企业微信回调地址，保持配置页简洁。
- 增加插件 Worker 日志查看与中文生命周期状态。
- 增加 NDU、NSRSS、Reminder 的插件级通知测试。

## 0.6.12 - 2026-09-01

- Add CleanLLM-style theme palettes, per-event template variable helpers, delivery filters, connection probes, and configuration export/import.
- Include plugin settings in configuration exports and validate imports before applying them.

## 0.6.11 - 2026-08-31

- Seed built-in notification templates only for fresh data volumes, preserving later user edits and deletions across restarts.
- Leave the login username field empty instead of prefilling `admin`.

## 0.6.10 - 2026-08-30

- Group registered template event types by module in the event selector, with Chinese labels and a custom-event option.

## 0.6.9 - 2026-08-30

- Preserve explicit empty image URLs so a request can disable a route default image.
- Normalize legacy scalar route channel and template bindings to arrays.

## 0.6.8 - 2026-08-30

- Add a Chinese-labelled picker for all registered native event types when creating or editing templates, with support for custom event type values.

## 0.6.7 - 2026-08-30

- Keep only the four built-in Emby templates used by the default setup: playback start/stop and movie/series library additions.

## 0.6.6 - 2026-08-30

- Decode clearly labelled double-escaped line breaks without changing command text.
- Seed and merge built-in Emby, PVE, and Watchtower notification templates.
- Update Compose examples to the current release.

## 0.6.1 - 2026-07-20

- Load monitoring and task navigation counts during the initial console refresh.
- Remove stale plugin task registrations after each successful worker activation.
- Classify descriptive PVE successful statuses correctly and treat unknown states as warnings.
- Label Watchtower passive reports clearly in the monitoring center.

## 0.6.0 - 2026-07-19

- Establish notification, monitoring, task, and marketplace domain boundaries.
- Add normalized monitor state, status events, scheduled tasks, and task run history.
- Add Monitoring Center and Task Center pages to the administration console.
- Record NDU, Watchtower, Nezha, and PVE backup health in the monitoring domain.
- Track Reminder and NSRSS cron execution through the shared task runtime.
- Introduce plugin manifest schema v2 capability declarations.

## 0.5.0 - 2026-07-19

- Run every third-party plugin in an isolated supervised worker process.
- Hot-apply plugin installs, updates, and removals without restarting the router.
- Keep the previous worker serving when candidate startup fails and restore plugin code automatically.
- Isolate plugin dependencies and persistent runtime data by plugin ID.

## 0.4.0 - 2026-07-19

- Add configurable JSON plugin sources and an admin plugin store.
- Support online plugin install, update detection, upgrade, and recoverable uninstall.
- Validate HTTPS endpoints and safely unpack plugin archives with size, path, symlink, manifest, and version checks.
- Keep replaced and removed plugin files under the persistent `plugin-backups` directory.

## 0.3.0 - 2026-07-14

- Restore Emby poster images for movie and episode notifications.
- Add daily SQLite-consistent backups with seven daily and four weekly copies.
- Enforce the configured notification history retention period.
- Add administrator login rate limiting and disable access logs by default.
- Add portable Docker Compose and tagged GHCR image releases.
