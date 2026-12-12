import { $, $$, icon } from './dom.js'
import { PAGES } from './constants.js'
import { state } from './state.js'
import { api } from './api.js'
import { applyAppearance } from './appearance.js'
import { toast } from '../components/toast.js'
import { closeModal } from '../components/modal.js'
import { errorState } from '../components/forms.js'

const pageRegistry = new Map()

export function registerPages(pageMap = {}) {
  for (const [name, pageModule] of Object.entries(pageMap)) {
    if (pageModule) pageRegistry.set(name, pageModule)
  }
}

export function getPage(name) {
  return pageRegistry.get(name) || null
}

export function getAllPages() {
  return Object.fromEntries(pageRegistry.entries())
}

export function currentPage() {
  const page = location.hash.slice(1).split('?')[0]
  return PAGES[page] ? page : 'dashboard'
}

export function showLogin() {
  clearInterval(state.logTimer)
  state.logTimer = null
  $('#app').hidden = true
  $('#login-view').hidden = false
  document.body.classList.remove('auth-pending')
  setTimeout(() => $('#login-form input[name="username"]')?.focus(), 40)
}

function sessionFlag(key) {
  try {
    if (sessionStorage.getItem(key)) return true
    sessionStorage.setItem(key, '1')
  } catch { /* storage may be unavailable; prompting again is harmless */ }
  return false
}

export async function showApp(session) {
  state.session = session
  $('#login-view').hidden = true
  $('#app').hidden = false
  $('#username').textContent = session.username || 'admin'
  $('#user-avatar').textContent = (session.username || 'A').slice(0, 1).toUpperCase()
  try {
    await loadCore()
    await renderPage()
  } catch (error) {
    $('#page-content').innerHTML = errorState(error.message)
    setServiceState(false, '数据加载失败')
  }
  document.body.classList.remove('auth-pending')
  clearInterval(state.healthTimer)
  state.healthTimer = setInterval(refreshHealth, 60000)
  if ((session.password_change_required || state.status?.password_change_required) && !sessionFlag('notify-password-prompted')) {
    setTimeout(() => getPage('settings')?.openPasswordForm?.(true), 120)
  }
}

export async function loadCore() {
  const [status, config, templatePayload, eventTypePayload, plugins, monitors, tasks, appearance] = await Promise.all([
    api('/api/admin/status'), api('/api/admin/config'), api('/api/admin/templates'), api('/api/admin/event-types'), api('/api/admin/plugins'),
    api('/api/admin/monitors'), api('/api/admin/tasks'), api('/api/admin/appearance'),
  ])
  state.status = status
  state.config = config
  state.templates = templatePayload.template || []
  state.eventTypes = eventTypePayload.event_types || []
  state.plugins = plugins || []
  state.monitors = monitors || { items: [], events: [], summary: {} }
  state.tasks = tasks || { items: [], runs: [], summary: {} }
  state.appearance = appearance || state.appearance
  applyAppearance(state.appearance)
  $('#nav-channels').textContent = status.channels
  $('#nav-routes').textContent = status.routes
  $('#nav-plugins').textContent = status.plugins
  $('#nav-monitors').textContent = state.monitors.summary?.total || 0
  $('#nav-tasks').textContent = state.tasks.summary?.total || 0
  $('#sidebar-version').textContent = `v${status.version}`
  refreshHealth()
}

export function setPageActions(page) {
  const customActions = getPage(page)?.pageActions?.()
  if (customActions !== undefined) {
    $('#page-actions').innerHTML = customActions
    return
  }
  const actions = {
    dashboard: `<button class="button secondary" data-action="refresh" aria-label="刷新">${icon('refresh')}<span>刷新</span></button>`,
    channels: `<button class="button primary" data-action="add-channel" aria-label="新增渠道">${icon('plus')}<span>新增渠道</span></button>`,
    routes: `<button class="button primary" data-action="add-route" aria-label="新增路由">${icon('plus')}<span>新增路由</span></button>`,
    templates: `<button class="button primary" data-action="add-template" aria-label="新增模板">${icon('plus')}<span>新增模板</span></button>`,
    monitors: `<button class="button secondary" data-action="refresh" aria-label="刷新">${icon('refresh')}<span>刷新</span></button>`,
    tasks: `<button class="button secondary" data-action="refresh" aria-label="刷新">${icon('refresh')}<span>刷新</span></button>`,
    deliveries: `<button class="button secondary" data-action="refresh" aria-label="刷新">${icon('refresh')}<span>刷新</span></button>`,
    logs: `<button class="button secondary" data-action="refresh" aria-label="刷新">${icon('refresh')}<span>刷新</span></button>`,
    plugins: `<button class="button secondary" data-action="manage-plugin-sources" aria-label="管理插件源">${icon('settings')}<span>插件源</span></button>`,
    settings: `<button class="button secondary" data-action="export-config" aria-label="导出配置">${icon('download')}<span>导出</span></button><button class="button secondary" data-action="import-config" aria-label="导入配置">${icon('upload')}<span>导入</span></button>`,
  }
  $('#page-actions').innerHTML = actions[page] || ''
}

export async function renderPage() {
  const page = currentPage()
  if (state.lastPage && state.lastPage !== page) {
    if (state.lastPage === 'settings') applyAppearance(state.appearance)
    state.query = ''
    $('#global-search').value = ''
  }
  state.lastPage = page
  clearInterval(state.logTimer)
  state.logTimer = null
  const [eyebrow, title, description] = PAGES[page]
  document.title = `${title} · Notify`
  $('#page-eyebrow').textContent = eyebrow
  $('#page-title').textContent = title
  $('#page-description').textContent = description
  $('#global-search').placeholder = isMobileLayout() ? '搜索' : `搜索${title}`
  $('#global-search').setAttribute('aria-label', `搜索${title}`)
  setPageActions(page)
  $$('#nav a').forEach(link => {
    const active = link.dataset.page === page
    link.classList.toggle('active', active)
    if (active) link.setAttribute('aria-current', 'page')
    else link.removeAttribute('aria-current')
  })
  closeMobileMenu()
  $('#page-content').setAttribute('aria-busy', 'true')
  $('#page-content').innerHTML = '<div class="skeleton page-skeleton"></div>'

  try {
    await getPage(page)?.onEnter?.()
    if (!state.status || !state.config) await loadCore()
    renderCurrent()
  } catch (error) {
    $('#page-content').innerHTML = errorState(error.message)
  } finally {
    $('#page-content').removeAttribute('aria-busy')
  }
}

export function renderCurrent() {
  const page = currentPage()
  const mod = getPage(page)
  if (!mod?.render) {
    $('#page-content').innerHTML = errorState(`未找到页面模块：${page}`)
    return
  }
  $('#page-content').innerHTML = mod.render()
}

export function setServiceState(ok, text) {
  const label = text || (ok ? '服务正常' : '服务异常')
  $('#service-pill')?.classList.toggle('down', !ok)
  $('#sidebar-status')?.classList.toggle('down', !ok)
  if ($('#service-pill-text')) $('#service-pill-text').textContent = label
  if ($('#sidebar-status-text')) $('#sidebar-status-text').textContent = ok ? '服务运行正常' : label
  $('.sidebar-status')?.setAttribute('title', label)
}

export async function refreshHealth() {
  try {
    const response = await fetch('/healthz', { cache: 'no-store' })
    const data = await response.json().catch(() => ({}))
    state.health = data
    setServiceState(response.ok, response.ok ? '服务正常' : '投递线程异常')
  } catch {
    state.health = null
    setServiceState(false, '无法连接服务')
  }
}

export function openMobileMenu() {
  $('#sidebar').classList.add('open')
  $('#mobile-backdrop').classList.add('open')
  syncMenuButton()
}

export function closeMobileMenu() {
  $('#sidebar').classList.remove('open')
  $('#mobile-backdrop').classList.remove('open')
  syncMenuButton()
}

export function isMobileLayout() {
  return matchMedia('(max-width: 820px)').matches
}

export function syncMenuButton() {
  const button = $('#menu-button')
  const menuIcon = $('#menu-icon')
  if (!button || !menuIcon) return
  const mobile = isMobileLayout()
  const collapsed = document.documentElement.classList.contains('sidebar-collapsed')
  const open = $('#sidebar')?.classList.contains('open') || false
  const label = mobile ? (open ? '关闭菜单' : '打开菜单') : (collapsed ? '展开侧栏' : '收起侧栏')
  menuIcon.setAttribute('href', mobile ? '#i-menu' : (collapsed ? '#i-sidebar-expand' : '#i-sidebar-collapse'))
  button.setAttribute('aria-label', label)
  button.setAttribute('title', label)
  button.setAttribute('aria-expanded', String(mobile ? open : !collapsed))
}

export function toggleNavigation() {
  if (isMobileLayout()) return $('#sidebar')?.classList.contains('open') ? closeMobileMenu() : openMobileMenu()
  document.documentElement.classList.toggle('sidebar-collapsed')
  localStorage.setItem('notify-sidebar', document.documentElement.classList.contains('sidebar-collapsed') ? 'collapsed' : 'expanded')
  syncMenuButton()
}

export async function saveConfig(nextConfig, message = '配置已保存') {
  await api('/api/admin/config', { method: 'PUT', body: JSON.stringify(nextConfig) })
  toast(message)
  closeModal()
  await loadCore()
  renderCurrent()
}

export async function saveTemplates(templates, message = '模板已保存') {
  await api('/api/admin/templates', { method: 'PUT', body: JSON.stringify({ template: templates }) })
  toast(message)
  closeModal()
  await loadCore()
  renderCurrent()
}
