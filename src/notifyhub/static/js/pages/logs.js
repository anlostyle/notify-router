import { escapeHtml } from '../core/dom.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { currentPage, renderCurrent } from '../core/navigation.js'
import { emptyState } from '../components/forms.js'

export async function enterLogs() {
  state.logs = await api('/api/admin/logs?limit=300')
  state.logTimer = setInterval(async () => {
    if (currentPage() !== 'logs') return
    try { state.logs = await api('/api/admin/logs?limit=300'); renderCurrent() } catch { /* next poll retries */ }
  }, 5000)
}

export function renderLogs() {
  const logs = state.logs.filter(item => matches(item.level, item.logger, item.message, item.time))
  if (!logs.length) return emptyState('terminal', state.query ? '没有匹配的日志' : '当前还没有运行日志', '页面每 5 秒自动刷新')
  return `<div class="log-view">${logs.slice().reverse().map(item => `<div class="log-line"><span class="log-time">${escapeHtml(item.time)}</span><span class="log-level ${escapeHtml(item.level)}">${escapeHtml(item.level)}</span><span class="log-name">${escapeHtml(item.logger)}</span><span>${escapeHtml(item.message)}</span></div>`).join('')}</div>`
}

export default {
  onEnter: enterLogs,
  render: renderLogs,
  actions: {},
}
