import { $, icon, escapeHtml } from '../core/dom.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { currentPage, loadCore, renderCurrent } from '../core/navigation.js'
import { toast, delay } from '../components/toast.js'
import { openModal, closeModal, confirmModal } from '../components/modal.js'
import { formField } from '../components/forms.js'

const HEALTH_STATUS_META = {
  healthy: { status: 'healthy', label: '运行中', badgeClass: 'active' },
  restarting: { status: 'restarting', label: '重启中', badgeClass: 'pending' },
  crashed: { status: 'crashed', label: '已熔断', badgeClass: 'failed' },
  stopped: { status: 'stopped', label: '已停止', badgeClass: 'idle' },
}

/**
 * 统一解析插件进程健康态，缺失 health_status 时按 running 平滑回退。
 */
function pluginHealthMeta(plugin) {
  const raw = typeof plugin?.health_status === 'string' ? plugin.health_status.trim() : ''
  if (raw && HEALTH_STATUS_META[raw]) return HEALTH_STATUS_META[raw]
  return plugin?.running === false ? HEALTH_STATUS_META.stopped : HEALTH_STATUS_META.healthy
}

function normalizeErrorText(value) {
  return typeof value === 'string' ? value.trim() : String(value || '').trim()
}

/**
 * 为 title 提示生成单行、长度受控的脱敏错误摘要，避免超长栈信息撑乱悬浮提示。
 */
function summarizeErrorTitle(message, maxLength = 140) {
  const compact = normalizeErrorText(message).replace(/\s+/g, ' ')
  if (compact.length <= maxLength) return compact
  return `${compact.slice(0, maxLength - 1)}…`
}

function loadPluginStore() {
  const request = ++state.pluginStoreRequest
  api('/api/admin/plugin-store').then(payload => {
    if (request !== state.pluginStoreRequest || currentPage() !== 'plugins') return
    state.pluginStore = payload || { sources: [], plugins: [] }
    state.pluginStoreLoading = false
    renderCurrent()
  }).catch(error => {
    if (request !== state.pluginStoreRequest || currentPage() !== 'plugins') return
    state.pluginStoreLoading = false
    state.pluginStoreError = error.message || '无法加载插件商店'
    renderCurrent()
  })
}

export function enterPlugins() {
  state.pluginStoreLoading = true
  state.pluginStoreError = ''
  loadPluginStore()
}

function renderInstalledPluginCard(plugin) {
  const canTest = (plugin.capabilities || []).includes('notify.test')
  const id = escapeHtml(plugin.id)
  const health = pluginHealthMeta(plugin)
  const restartCount = Math.max(0, Number(plugin.restart_count) || 0)
  const lastError = normalizeErrorText(plugin.last_error)

  const restartTag = restartCount > 0
    ? `<span class="tag plugin-restart-tag">重启 ${restartCount} 次</span>`
    : ''
  const capabilityTags = (plugin.capabilities || [])
    .map(value => `<span class="tag">${escapeHtml(value)}</span>`)
    .join('')
  const errorSummary = lastError
    ? `<button type="button" class="plugin-error-summary" data-action="plugin-logs" data-id="${id}" title="${escapeHtml(summarizeErrorTitle(lastError))}" aria-label="查看插件异常日志">${icon('alert')}<span>${escapeHtml(lastError)}</span></button>`
    : ''

  return `<article class="entity-card"><div class="entity-head"><span class="entity-icon">${icon('plug')}</span><div class="entity-title"><h3>${escapeHtml(plugin.name || plugin.id)}</h3><p><span class="mono">${id}</span> · v${escapeHtml(plugin.version || '—')}</p></div><span class="status-badge ${health.badgeClass}">${health.label}</span></div><div class="entity-body"><p class="clamp">${escapeHtml(plugin.description || '暂无插件说明')}</p><div class="tag-list">${restartTag}${capabilityTags}</div>${errorSummary}</div><div class="entity-actions plugin-actions"><div class="plugin-action-group">${plugin.has_frontend ? `<button class="icon-button plugin-action" data-action="open-plugin" data-id="${id}" aria-label="打开插件页面" title="打开页面">${icon('chevron')}</button>` : ''}<button class="icon-button plugin-action" data-action="plugin-docs" data-id="${id}" aria-label="查看使用说明" title="使用说明">${icon('file')}</button><button class="icon-button plugin-action" data-action="plugin-logs" data-id="${id}" aria-label="查看插件日志" title="日志">${icon('terminal')}</button>${canTest ? `<button class="icon-button plugin-action" data-action="test-plugin" data-id="${id}" aria-label="测试通知" title="测试通知">${icon('send')}</button>` : ''}</div><button class="icon-button plugin-action" data-action="edit-plugin" data-id="${id}" aria-label="配置插件" title="配置">${icon('settings')}</button></div></article>`
}

export function renderPlugins() {
  const plugins = state.plugins.filter(item => {
    const health = pluginHealthMeta(item)
    return matches(item.name, item.id, item.description, item.version, item.health_status, health.label, item.last_error)
  })
  const catalog = (state.pluginStore.plugins || []).filter(item => matches(item.name, item.id, item.description, item.version, item.author))
  const sources = state.pluginStore.sources || []

  const installedCards = plugins.length
    ? `<div class="entity-grid">${plugins.map(renderInstalledPluginCard).join('')}</div>`
    : `<div class="panel-empty">${state.query ? '没有匹配的已加载插件' : '当前没有已加载的插件'}</div>`
  const installed = `<section class="entity-group"><h2 class="group-title">已加载插件<span>${plugins.length}</span></h2>${installedCards}</section>`

  if (!sources.length && !state.pluginStoreLoading && !state.pluginStoreError) {
    return `${installed}<div class="notice">${icon('plug')}<div><strong>插件商店</strong><p>添加插件源（公开的 JSON 索引地址）后，可以在这里在线安装和更新插件。</p></div><button class="button secondary small" data-action="manage-plugin-sources">添加插件源</button></div>`
  }

  const storeCards = catalog.length ? `<div class="entity-grid">${catalog.map(plugin => {
    const action = plugin.update_available ? 'update-plugin' : plugin.installed ? '' : 'install-plugin'
    const label = plugin.update_available ? `更新到 v${escapeHtml(plugin.version)}` : plugin.installed ? '已是最新版' : '安装'
    return `<article class="entity-card"><div class="entity-head"><span class="entity-icon">${icon('plug')}</span><div class="entity-title"><h3>${escapeHtml(plugin.name || plugin.id)}</h3><p>${escapeHtml(plugin.author || '第三方开发者')} · v${escapeHtml(plugin.version)}</p></div><span class="status-badge ${plugin.update_available ? 'pending' : plugin.installed ? 'active' : 'idle'}">${plugin.update_available ? '可更新' : plugin.installed ? '已安装' : '未安装'}</span></div><div class="entity-body"><p class="clamp">${escapeHtml(plugin.description || '暂无插件说明')}</p>${plugin.installed_version ? `<small>本地版本 v${escapeHtml(plugin.installed_version)}</small>` : ''}</div><div class="entity-actions">${action ? `<button class="button primary small" data-action="${action}" data-id="${escapeHtml(plugin.id)}" data-source="${escapeHtml(plugin.source_url)}">${label}</button>` : `<button class="button secondary small" disabled>${label}</button>`}<span class="spacer"></span>${plugin.installed ? `<button class="button danger small" data-action="uninstall-plugin" data-id="${escapeHtml(plugin.id)}">卸载</button>` : ''}</div></article>`
  }).join('')}</div>`
    : state.pluginStoreLoading ? '<div class="panel-empty">正在加载插件商店…</div>'
      : state.pluginStoreError ? `<div class="panel-empty error">插件商店加载失败：${escapeHtml(state.pluginStoreError)}</div>`
        : '<div class="panel-empty">插件源中没有匹配的插件</div>'

  const sourceTags = sources.map(source => `<span class="tag ${source.status === 'error' ? 'danger' : ''}" title="${escapeHtml(source.error || source.url)}">${escapeHtml(source.name)} · ${source.status === 'ok' ? '正常' : '异常'}</span>`).join('')
  return `${installed}<section class="entity-group"><h2 class="group-title">插件商店<span>${catalog.length}</span>${sourceTags ? `<span class="group-tags">${sourceTags}</span>` : ''}</h2>${storeCards}</section>`
}

function isSecretField(name) {
  const key = String(name).toLowerCase().replaceAll('-', '_')
  return ['key', 'webhook_url'].includes(key) || ['secret', 'token', 'password', 'api_key', 'apikey', 'aeskey'].some(part => key.includes(part))
}

function pluginOptions(field) {
  if (Array.isArray(field.options)) return field.options.map(item => [item.value, item.label || item.value])
  if (field.enumValuesRef === 'RouterList') return (state.config.routes || []).map(item => [item.route_id, item.route_name])
  if (field.enumValuesRef === 'ChannelList') return (state.config.channels || []).map(item => [item.name, item.name])
  if (field.enumValuesRef === 'TemplateList') return state.templates.map(item => [item.name, item.name])
  return []
}

function pluginField(field, value) {
  const name = field.fieldName
  const options = pluginOptions(field)
  const multiple = field.fieldType === 'multi_select' || field.multiValue === true
  if (multiple && options.length) {
    const selected = Array.isArray(value) ? value.map(String) : String(value || '').split(',').filter(Boolean)
    return `<div class="field"><span>${escapeHtml(field.label || name)}</span><div class="multi-select">${options.map(([optionValue, optionLabel]) => `<label class="choice"><input type="checkbox" name="plugin_${escapeHtml(name)}" value="${escapeHtml(optionValue)}" ${selected.includes(String(optionValue)) ? 'checked' : ''}>${escapeHtml(optionLabel)}</label>`).join('')}</div>${field.helpText ? `<small>${escapeHtml(field.helpText)}</small>` : ''}</div>`
  }
  if (field.fieldType === 'enum' && options.length) return formField(`plugin_${name}`, field.label || name, 'select', value ?? field.defaultValue ?? '', '', field.helpText || '', options)
  const type = field.fieldType === 'number' ? 'number' : field.fieldType === 'text' ? 'textarea' : isSecretField(name) ? 'password' : 'text'
  return formField(`plugin_${name}`, field.label || name, type, Array.isArray(value) ? value.join(',') : value ?? field.defaultValue ?? '', '', field.helpText || '')
}

function pluginHelp(plugin) {
  const fields = plugin.helpTextField || []
  if (!fields.length) return ''
  const siteUrl = String(state.config?.app?.site_url || location.origin).replace(/\/+$/, '')
  return `<div class="form-section">${fields.map(field => {
    const value = String(field.value || '').replaceAll('{site_url}', siteUrl)
    if (field.fieldType === 'title') return `<h3 class="form-section-title">${escapeHtml(value)}</h3>`
    if (field.fieldType === 'code') return `<div class="form-note"><strong>企业微信回调 URL</strong><code class="code" style="display:block;margin-top:8px;overflow-wrap:anywhere">${escapeHtml(value)}</code></div>`
    return `<p class="form-note">${escapeHtml(value)}</p>`
  }).join('')}</div>`
}

function pluginDocs(plugin) {
  const docs = plugin.documentation && typeof plugin.documentation === 'object' ? plugin.documentation : {}
  const sections = []
  if (typeof plugin.documentation === 'string' && plugin.documentation.trim()) sections.push(`<div class="form-note">${escapeHtml(plugin.documentation)}</div>`)
  if (docs.summary) sections.push(`<div class="form-note">${escapeHtml(docs.summary)}</div>`)
  const listSection = (title, values) => {
    if (!Array.isArray(values) || !values.length) return
    sections.push(`<div class="form-section"><h3 class="form-section-title">${escapeHtml(title)}</h3><ol class="plugin-doc-list">${values.map(value => `<li>${escapeHtml(value)}</li>`).join('')}</ol></div>`)
  }
  listSection('配置步骤', docs.setup)
  listSection('使用方式', docs.usage)
  if (Array.isArray(docs.callbacks) && docs.callbacks.length) {
    const siteUrl = String(state.config?.app?.site_url || location.origin).replace(/\/+$/, '')
    sections.push(`<div class="form-section"><h3 class="form-section-title">回调地址</h3>${docs.callbacks.map(item => `<div class="form-note"><strong>${escapeHtml(item.name || '回调地址')}</strong>${item.method ? `<span class="tag purple" style="margin-left:8px">${escapeHtml(item.method)}</span>` : ''}<code class="code plugin-doc-code">${escapeHtml(String(item.url || '').replaceAll('{site_url}', siteUrl))}</code></div>`).join('')}</div>`)
  }
  if (Array.isArray(docs.examples) && docs.examples.length) {
    sections.push(`<div class="form-section"><h3 class="form-section-title">示例</h3>${docs.examples.map(item => `<div class="form-note"><strong>${escapeHtml(item.title || '示例')}</strong><code class="code plugin-doc-code">${escapeHtml(item.code || '')}</code></div>`).join('')}</div>`)
  }
  listSection('注意事项', docs.notes)
  if (!sections.length) return pluginHelp(plugin) || '<p class="form-note">这个插件暂时没有补充使用说明。</p>'
  return sections.join('')
}

function openPluginDocs(plugin) {
  if (!plugin) return
  openModal({ eyebrow: '插件说明', title: plugin.name || plugin.id, body: pluginDocs(plugin), wide: true, noSubmit: true })
}

async function openPluginLogs(plugin) {
  if (!plugin) return
  openModal({ eyebrow: '插件日志', title: plugin.name || plugin.id, body: '<p class="form-note">正在加载日志…</p>', wide: true, noSubmit: true })
  const revision = state.modalRevision
  const render = logs => {
    if (revision !== state.modalRevision || !$('#modal').open) return
    const latestPlugin = state.plugins.find(item => item.id === plugin.id) || plugin
    const health = pluginHealthMeta(latestPlugin)
    const restartCount = Math.max(0, Number(latestPlugin.restart_count) || 0)
    const lastError = normalizeErrorText(latestPlugin.last_error)

    const statusBadge = `<span class="status-badge ${health.badgeClass}">${health.label}</span>`
    const restartTag = restartCount > 0 ? `<span class="tag plugin-restart-tag">重启 ${restartCount} 次</span>` : ''
    const metaRight = logs.length ? `<span class="form-note">最近 ${logs.length} 条</span>` : ''
    const metaHtml = `<div class="plugin-log-meta"><div class="plugin-log-status">${statusBadge}${restartTag}</div>${metaRight}</div>`
    const errorBanner = lastError
      ? `<div class="plugin-error-banner" role="alert"><div class="plugin-error-banner-head">${icon('alert')}<span>最近异常信息</span></div><pre class="error-block">${escapeHtml(lastError)}</pre></div>`
      : ''

    const logBody = logs.length
      ? `<div class="log-view">${logs.slice().reverse().map(item => `<div class="log-line"><span class="log-time">${escapeHtml(item.time)}</span><span class="log-level ${escapeHtml(item.level)}">${escapeHtml(item.level)}</span><span class="log-name">${escapeHtml(item.logger)}</span><span>${escapeHtml(item.message)}</span></div>`).join('')}</div>`
      : '<p class="form-note">暂无插件日志。Worker 启动、任务执行和异常会显示在这里。</p>'
    $('#modal-body').innerHTML = `${metaHtml}${errorBanner}${logBody}`
  }
  const refresh = async () => {
    try { render(await api(`/api/admin/plugins/${encodeURIComponent(plugin.id)}/logs?limit=300`)) } catch (error) { render([{ time: '', level: 'ERROR', logger: 'notify', message: error.message }]) }
  }
  await refresh()
  state.pluginLogTimer = setInterval(refresh, 4000)
}

async function openPluginTest(plugin) {
  if (!plugin) return
  const routes = state.config.routes || []
  const routeOptions = routes.map(item => [item.route_id, item.route_name || item.route_id])
  let config = {}
  try { config = await api(`/api/admin/plugins/${encodeURIComponent(plugin.id)}/config`) || {} } catch { /* route can still be selected manually */ }
  const selected = config.route_id || config.notify_route || config.notify_route_id || (routes.length === 1 ? routes[0].route_id : '')
  openModal({
    eyebrow: '插件通知测试', title: `测试 · ${plugin.name || plugin.id}`,
    body: `${formField('route_id', '通知路由', 'select', selected, '', '模拟插件事件并通过真实通知路由发送。', routeOptions)}${formField('title', '通知标题', 'text', `[测试] ${plugin.name || plugin.id}`)}${formField('content', '通知内容', 'textarea', '这是一条来自插件的测试通知，用于验证插件配置的通知路由。')}`,
    submitText: '发送测试通知',
    onSubmit: async form => {
      const data = new FormData(form)
      const routeId = String(data.get('route_id') || '').trim()
      if (!routeId) throw new Error('请选择通知路由')
      const result = await api(`/api/admin/plugins/${encodeURIComponent(plugin.id)}/test`, { method: 'POST', body: JSON.stringify({ route_id: routeId, title: data.get('title'), content: data.get('content') }) })
      closeModal()
      toast('测试通知已加入队列', `路由：${result.route_id}`)
      setTimeout(async () => { await loadCore(); if (currentPage() === 'deliveries') renderCurrent() }, 800)
    },
  })
}

function openPluginSources() {
  const sources = (state.config.app?.plugin_sources || []).join('\n')
  openModal({
    eyebrow: '插件商店', title: '管理插件源', wide: true,
    body: `${formField('sources', '插件源地址', 'textarea', sources, 'https://raw.githubusercontent.com/example/plugins/main/plugin-store.json', '每行一个公开 HTTPS JSON 索引地址，最多 10 个。安装第三方插件等同于允许其代码在容器内运行。')}`,
    onSubmit: async form => {
      const values = String(new FormData(form).get('sources') || '').split(/\r?\n/).map(item => item.trim()).filter(Boolean)
      await api('/api/admin/plugin-store/sources', { method: 'PUT', body: JSON.stringify({ sources: values }) })
      closeModal()
      await loadCore()
      state.pluginStore = await api('/api/admin/plugin-store')
      renderCurrent()
      toast('插件源已保存')
    },
  })
}

async function openPluginForm(plugin) {
  if (!plugin) return
  const config = await api(`/api/admin/plugins/${encodeURIComponent(plugin.id)}/config`)
  const fields = plugin.configField || []
  const body = `${fields.length ? fields.map(field => pluginField(field, config[field.fieldName])).join('') : '<p class="form-note">这个插件没有通用配置项，请使用插件自己的页面完成操作。</p>'}`
  openModal({
    eyebrow: '插件设置', title: plugin.name || plugin.id, body,
    noSubmit: !fields.length,
    onSubmit: fields.length ? async form => {
      const data = new FormData(form)
      const next = { ...config }
      for (const field of fields) {
        const name = field.fieldName
        const multiple = field.fieldType === 'multi_select' || field.multiValue === true
        if (multiple && pluginOptions(field).length) {
          next[name] = data.getAll(`plugin_${name}`).map(String)
          continue
        }
        let value = String(data.get(`plugin_${name}`) ?? '').trim()
        if (field.fieldType === 'number' && value !== '') value = Number(value)
        next[name] = value
      }
      await api(`/api/admin/plugins/${encodeURIComponent(plugin.id)}/config`, { method: 'PUT', body: JSON.stringify(next) })
      toast('插件配置已保存', '重启服务后加载新的插件设置')
      closeModal()
    } : null,
  })
}

async function finishPluginChange(message, result = {}) {
  if (result.hot_applied && !result.restart_required) {
    await loadCore()
    renderCurrent()
    return toast(message, '新版插件已热应用，Notify Router 无需重启')
  }
  if (!state.status.admin_restart) {
    state.pluginStore = await api('/api/admin/plugin-store')
    renderCurrent()
    return toast(message, '请重启 Notify Router 容器使变更生效')
  }
  toast(message, 'Notify Router 正在重启，页面会自动恢复')
  await api('/api/admin/restart', { method: 'POST' })
  await delay(1500)
  let sawOffline = false
  for (let attempt = 0; attempt < 60; attempt += 1) {
    try {
      const response = await fetch('/healthz', { cache: 'no-store' })
      if (response.ok && (sawOffline || attempt >= 2)) return location.reload()
    } catch {
      sawOffline = true
    }
    await delay(1000)
  }
  location.reload()
}

export const pluginActions = {
  'manage-plugin-sources': () => openPluginSources(),
  'install-plugin': target => confirmModal('安装插件', `确定安装“${target.dataset.id}”吗？系统会只热切换这个插件，失败时自动回滚。`, async () => {
    const result = await api('/api/admin/plugin-store/install', { method: 'POST', body: JSON.stringify({ source_url: target.dataset.source, plugin_id: target.dataset.id }) })
    closeModal()
    await finishPluginChange('插件已安装', result)
  }),
  'update-plugin': target => confirmModal('更新插件', `确定更新“${target.dataset.id}”吗？系统会只热切换这个插件，失败时自动回滚。`, async () => {
    const result = await api('/api/admin/plugin-store/install', { method: 'POST', body: JSON.stringify({ source_url: target.dataset.source, plugin_id: target.dataset.id }) })
    closeModal()
    await finishPluginChange('插件已更新', result)
  }),
  'uninstall-plugin': target => confirmModal('卸载插件', `确定卸载“${target.dataset.id}”吗？只会停止这个插件，代码移入备份目录，配置和历史数据不会删除。`, async () => {
    const result = await api(`/api/admin/plugin-store/plugins/${encodeURIComponent(target.dataset.id)}`, { method: 'DELETE' })
    closeModal()
    await finishPluginChange('插件已卸载', result)
  }, true),
  'edit-plugin': target => openPluginForm(state.plugins.find(item => item.id === target.dataset.id)),
  'plugin-docs': target => openPluginDocs(state.plugins.find(item => item.id === target.dataset.id)),
  'plugin-logs': target => openPluginLogs(state.plugins.find(item => item.id === target.dataset.id)),
  'test-plugin': target => openPluginTest(state.plugins.find(item => item.id === target.dataset.id)),
  'open-plugin': target => window.open(`/api/plugins/${encodeURIComponent(target.dataset.id)}/frontend/`, '_blank', 'noopener'),
}

export default {
  onEnter: enterPlugins,
  render: renderPlugins,
  actions: pluginActions,
}
