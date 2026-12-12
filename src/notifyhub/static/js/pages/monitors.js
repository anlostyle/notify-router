import { $, icon, escapeHtml, formatDate } from '../core/dom.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { emptyState } from '../components/forms.js'
import { statCard } from '../components/cards.js'

export async function enterMonitors() {
  $('#page-content').innerHTML = '<div class="skeleton"></div>'
  state.monitors = await api('/api/admin/monitors')
  $('#nav-monitors').textContent = state.monitors.summary?.total || 0
}

export function renderMonitors() {
  const summary = state.monitors.summary || {}
  const items = (state.monitors.items || []).filter(item => matches(item.name, item.provider, item.category, item.status, item.summary))
  const events = state.monitors.events || []
  const cards = items.length ? `<div class="entity-grid">${items.map(item => {
    const healthy = ['up', 'healthy', 'ok'].includes(item.status)
    return `<article class="entity-card"><div class="entity-head"><span class="entity-icon">${icon('monitor')}</span><div class="entity-title"><h3>${escapeHtml(item.name)}</h3><p>${escapeHtml(item.provider)} · ${escapeHtml(item.category)}</p></div><span class="status-badge ${healthy ? 'active' : 'failed'}">${healthy ? '正常' : '需关注'}</span></div><div class="entity-body"><p>${escapeHtml(item.summary || '暂无状态说明')}</p></div><div class="entity-actions"><small>检查：${escapeHtml(formatDate(item.last_checked_at))}</small><span class="spacer"></span><span class="tag">${escapeHtml(item.status)}</span></div></article>`
  }).join('')}</div>` : emptyState('monitor', '还没有监控数据', 'NDU、Watchtower、哪吒或 PVE 产生状态后会显示在这里')
  const history = events.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>事件</th><th>来源</th><th>状态</th><th>时间</th></tr></thead><tbody>${events.slice(0, 50).map(item => `<tr><td data-label="事件"><div class="cell-title"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.summary)}</small></div></td><td data-label="来源">${escapeHtml(item.source)}</td><td data-label="状态"><span class="status-badge ${item.status === 'resolved' ? 'active' : 'pending'}">${item.status === 'resolved' ? '已恢复' : '事件'}</span></td><td data-label="时间">${escapeHtml(formatDate(item.created_at))}</td></tr>`).join('')}</tbody></table></div>` : ''
  return `<div class="stats-grid">${statCard('监控项', summary.total || 0, '统一状态入口', 'monitor', 'purple')}${statCard('运行正常', summary.healthy || 0, '最近检查健康', 'check', 'green')}${statCard('需要关注', summary.attention || 0, '异常或警告', 'alert', 'orange')}</div>${cards}<section class="panel" style="margin-top:18px"><header class="panel-header"><div><h2>状态事件</h2><p>异常与恢复历史</p></div></header><div class="panel-body">${history || '暂无状态变化'}</div></section>`
}

export default {
  onEnter: enterMonitors,
  render: renderMonitors,
  actions: {},
}
