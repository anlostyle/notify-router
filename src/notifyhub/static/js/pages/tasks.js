import { $, escapeHtml, formatDate } from '../core/dom.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { emptyState } from '../components/forms.js'
import { statCard } from '../components/cards.js'

export async function enterTasks() {
  $('#page-content').innerHTML = '<div class="skeleton"></div>'
  state.tasks = await api('/api/admin/tasks')
  $('#nav-tasks').textContent = state.tasks.summary?.total || 0
}

export function renderTasks() {
  const summary = state.tasks.summary || {}
  const items = (state.tasks.items || []).filter(item => matches(item.name, item.plugin_id, item.schedule, item.last_status))
  const rows = items.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>任务</th><th>来源</th><th>计划</th><th>最近状态</th><th>最近完成</th></tr></thead><tbody>${items.map(item => `<tr><td data-label="任务"><strong>${escapeHtml(item.name)}</strong></td><td data-label="来源"><span class="tag purple">${escapeHtml(item.plugin_id)}</span></td><td data-label="计划"><code class="code">${escapeHtml(item.schedule)}</code></td><td data-label="最近状态"><span class="status-badge ${item.last_status === 'success' ? 'active' : item.last_status === 'failed' ? 'failed' : 'pending'}">${escapeHtml(item.last_status)}</span></td><td data-label="最近完成">${escapeHtml(formatDate(item.last_finished_at))}</td></tr>`).join('')}</tbody></table></div>` : emptyState('task', '还没有已注册任务', 'Reminder、NSRSS 等插件注册定时任务后会显示在这里')
  return `<div class="stats-grid">${statCard('全部任务', summary.total || 0, '插件与系统任务', 'task', 'purple')}${statCard('已启用', summary.enabled || 0, '由调度器管理', 'check', 'green')}${statCard('执行失败', summary.failed || 0, `运行中 ${summary.running || 0}`, 'alert', 'orange')}</div>${rows}`
}

export default {
  onEnter: enterTasks,
  render: renderTasks,
  actions: {},
}
