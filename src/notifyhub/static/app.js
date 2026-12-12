import { $, $$ } from './js/core/dom.js'
import { DELIVERY_BATCH_SIZE } from './js/core/constants.js'
import { state } from './js/core/state.js'
import { api, setUnauthorizedHandler } from './js/core/api.js'
import { applyAppearance, appearanceFromControls, setAppearanceUpdatedHandler, setPalette, setTheme, togglePaletteMenu } from './js/core/appearance.js'
import { closeMobileMenu, currentPage, getAllPages, getPage, loadCore, registerPages, renderCurrent, renderPage, showApp, showLogin, syncMenuButton, toggleNavigation } from './js/core/navigation.js'
import { toast, delay } from './js/components/toast.js'
import { closeModal, confirmModal, stopPluginLogRefresh } from './js/components/modal.js'
import { setDeliveryUpdatedHandler } from './js/components/delivery_detail.js'

import dashboard from './js/pages/dashboard.js'
import channels from './js/pages/channels.js'
import routes from './js/pages/routes.js'
import templates from './js/pages/templates.js'
import monitors from './js/pages/monitors.js'
import tasks from './js/pages/tasks.js'
import plugins from './js/pages/plugins.js'
import deliveries from './js/pages/deliveries.js'
import logs from './js/pages/logs.js'
import settings from './js/pages/settings.js'

setUnauthorizedHandler(showLogin)
setAppearanceUpdatedHandler(() => {
  if (currentPage() === 'settings') renderCurrent()
})
setDeliveryUpdatedHandler(renderPage)

registerPages({
  dashboard,
  channels,
  routes,
  templates,
  monitors,
  tasks,
  plugins,
  deliveries,
  logs,
  settings,
})

async function handleAction(action, target, event) {
  if (action === 'open-menu') return toggleNavigation()
  if (action === 'close-menu') return closeMobileMenu()
  if (action === 'close-modal') return closeModal()
  if (action === 'toggle-theme') return setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark')
  if (action === 'toggle-palette') return togglePaletteMenu(target)
  if (action === 'restart-service') return confirmModal('重启 Notify Router', '确定要重启服务吗？当前通知会在服务恢复后继续处理。', async () => {
    await api('/api/admin/restart', { method: 'POST' })
    toast('服务正在重启', '页面将在服务恢复后自动刷新')
    await delay(1200)
    for (let attempt = 0; attempt < 30; attempt += 1) {
      try { if ((await fetch('/healthz', { cache: 'no-store' })).ok) return location.reload() } catch {}
      await delay(1000)
    }
    location.reload()
  })
  if (action === 'user-menu') {
    const menu = $('#user-menu')
    menu.hidden = !menu.hidden
    target.setAttribute('aria-expanded', String(!menu.hidden))
    return
  }
  if (action === 'logout') {
    await api('/api/admin/logout', { method: 'POST' })
    $('#user-menu').hidden = true
    $('[data-action="user-menu"]')?.setAttribute('aria-expanded', 'false')
    return showLogin()
  }
  if (action === 'refresh') {
    await loadCore()
    await renderPage()
    return toast('数据已刷新')
  }
  if (action === 'reload-data') {
    await loadCore()
    await renderPage()
    return
  }

  const currentAction = getPage(currentPage())?.actions?.[action]
  if (currentAction) return currentAction(target, event)
  for (const pageModule of Object.values(getAllPages())) {
    const pageAction = pageModule?.actions?.[action]
    if (pageAction) return pageAction(target, event)
  }
}

$('#login-form').addEventListener('submit', async event => {
  event.preventDefault()
  const form = event.currentTarget
  const submit = form.querySelector('button[type="submit"]')
  const error = $('#login-error')
  submit.disabled = true
  error.textContent = ''
  try {
    const data = new FormData(form)
    const session = await api('/api/admin/login', { method: 'POST', body: JSON.stringify({ username: data.get('username'), password: data.get('password') }) })
    form.reset()
    await showApp(session)
  } catch (reason) {
    error.textContent = reason.message
  } finally {
    submit.disabled = false
  }
})

$('#modal-form').addEventListener('submit', async event => {
  event.preventDefault()
  if (!state.modalSubmit) return closeModal()
  const submit = $('#modal-submit')
  submit.disabled = true
  try {
    await state.modalSubmit(event.currentTarget)
  } catch (reason) {
    toast('操作失败', reason.message, 'error')
  } finally {
    submit.disabled = false
  }
})

document.addEventListener('click', async event => {
  const pageLink = event.target.closest('#nav a[data-page]')
  if (pageLink && pageLink.dataset.page !== currentPage()) {
    $('#page-content').setAttribute('aria-busy', 'true')
    $('#page-content').innerHTML = '<div class="skeleton page-skeleton"></div>'
  }
  const palette = event.target.closest('[data-palette]')
  if (palette) {
    setPalette(Number(palette.dataset.palette))
    $('#palette-menu')?.remove()
    $$('[data-action="toggle-palette"]').forEach(button => button.setAttribute('aria-expanded', 'false'))
    return
  }
  const target = event.target.closest('[data-action]')
  if (!target) {
    if (!event.target.closest('#palette-menu')) {
      $('#palette-menu')?.remove()
      $$('[data-action="toggle-palette"]').forEach(button => button.setAttribute('aria-expanded', 'false'))
    }
    if (!event.target.closest('#user-menu')) {
      $('#user-menu').hidden = true
      $('[data-action="user-menu"]')?.setAttribute('aria-expanded', 'false')
    }
    return
  }
  if (!target.closest('#user-menu') && target.dataset.action !== 'user-menu') {
    $('#user-menu').hidden = true
    $('[data-action="user-menu"]')?.setAttribute('aria-expanded', 'false')
  }
  try { await handleAction(target.dataset.action, target, event) } catch (reason) { toast('操作失败', reason.message, 'error') }
})

$('#mobile-backdrop').addEventListener('click', closeMobileMenu)
window.addEventListener('resize', syncMenuButton)

$('#modal').addEventListener('close', () => {
  stopPluginLogRefresh()
  state.modalRevision += 1
  state.modalSubmit = null
  const returnFocus = state.modalReturnFocus
  state.modalReturnFocus = null
  if (returnFocus?.isConnected) returnFocus.focus()
})

$('#global-search').addEventListener('input', event => {
  state.query = event.target.value
  if (currentPage() === 'deliveries') state.deliveryVisible = DELIVERY_BATCH_SIZE
  renderCurrent()
})

document.addEventListener('input', event => {
  if (!event.target.matches('[data-appearance-setting]')) return
  const output = $(`#${event.target.id}-value`)
  if (output) output.textContent = `${event.target.value}%`
  applyAppearance(appearanceFromControls(), false)
})

document.addEventListener('change', event => {
  if (event.target.matches('.delivery-filter')) { state.deliveryFilters[event.target.dataset.filter] = event.target.value; renderPage().catch(reason => toast('加载失败', reason.message, 'error')) }
})

document.addEventListener('keydown', event => {
  if ((event.key === 'Enter' || event.key === ' ') && event.target.matches('.appearance-thumb[data-action="select-background"]')) {
    event.preventDefault()
    event.target.click()
    return
  }
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    $('#global-search')?.focus()
  }
  if (event.key === 'Escape') {
    closeMobileMenu()
    $('#palette-menu')?.remove()
    $$('[data-action="toggle-palette"]').forEach(button => button.setAttribute('aria-expanded', 'false'))
    $('#user-menu').hidden = true
    $('[data-action="user-menu"]')?.setAttribute('aria-expanded', 'false')
  }
})

window.addEventListener('hashchange', () => renderPage().catch(reason => toast('加载失败', reason.message, 'error')))

async function boot() {
  $('.search kbd').textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'
  $$('#nav a[data-page]').forEach(link => { link.title = link.querySelector('span')?.textContent.trim() || '' })
  $('.sidebar-status')?.setAttribute('title', '服务运行正常')
  syncMenuButton()
  $$('[data-action="toggle-palette"]').forEach(button => button.setAttribute('aria-expanded', 'false'))
  const preferred = localStorage.getItem('notify-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')
  setTheme(preferred)
  setPalette(Number(localStorage.getItem('notify-palette') || 7))
  const [appearanceResult, sessionResult] = await Promise.allSettled([api('/api/appearance'), api('/api/admin/session')])
  if (appearanceResult.status === 'fulfilled') {
    state.appearance = appearanceResult.value || state.appearance
    applyAppearance(state.appearance)
  }
  try {
    if (sessionResult.status !== 'fulfilled') throw sessionResult.reason
    if (sessionResult.value.authenticated) await showApp(sessionResult.value)
    else showLogin()
  } catch {
    showLogin()
  }
}

boot()
