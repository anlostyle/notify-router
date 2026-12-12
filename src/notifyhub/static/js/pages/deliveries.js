import { $, icon, escapeHtml, formatDate, statusText } from '../core/dom.js'
import { DELIVERY_BATCH_SIZE } from '../core/constants.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { isMobileLayout, renderCurrent, renderPage } from '../core/navigation.js'
import { toast } from '../components/toast.js'
import { emptyState } from '../components/forms.js'
import { formatNumber, relativeTime } from '../components/cards.js'
import { openDeliveryDetail } from '../components/delivery_detail.js'

const DELIVERY_STATUS_FILTERS = [['', '全部'], ['sent', '已送达'], ['failed', '失败'], ['retry', '等待重试'], ['pending', '排队中'], ['processing', '发送中']]

function localDate(offsetDays = 0) {
  const date = new Date(Date.now() - offsetDays * 86400000)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

function deliveryRange() {
  const { date_from: from, date_to: to } = state.deliveryFilters
  if (!from && !to) return ''
  if (to && to !== localDate()) return 'custom'
  return ({ [localDate()]: 'today', [localDate(6)]: '7d', [localDate(29)]: '30d' })[from] || 'custom'
}

function activeDeliveryFilters() {
  return Object.values(state.deliveryFilters).filter(Boolean).length
}

export async function enterDeliveries() {
  $('#page-content').innerHTML = '<div class="skeleton"></div>'
  state.deliveryVisible = DELIVERY_BATCH_SIZE
  const filters = { ...state.deliveryFilters, status: state.deliveryStatus }
  const suffix = Object.entries(filters).filter(([, value]) => value).map(([key, value]) => `&${key}=${encodeURIComponent(value)}`).join('')
  state.deliveries = await api(`/api/admin/deliveries?limit=300${suffix}`)
}

export function renderDeliveries() {
  const deliveries = state.deliveries.filter(item => matches(item.title, item.content, item.route_name, item.channel_name, item.last_error))
  const visible = deliveries.slice(0, state.deliveryVisible)
  if (state.deliveryFiltersOpen == null) state.deliveryFiltersOpen = !isMobileLayout() || activeDeliveryFilters() > 0
  const filters = state.deliveryFilters
  const option = (value, label, selected) => `<option value="${escapeHtml(value)}" ${selected === value ? 'selected' : ''}>${escapeHtml(label)}</option>`
  const routeOptions = (state.config.routes || []).map(route => option(route.route_id, route.route_name || route.route_id, filters.route_id)).join('')
  const channelOptions = (state.config.channels || []).map(channel => option(channel.name, channel.name, filters.channel_name)).join('')
  const range = deliveryRange()
  const rangeChip = (value, label) => `<button type="button" class="chip ${range === value ? 'active' : ''}" data-action="delivery-range" data-range="${value}">${label}</button>`
  const active = activeDeliveryFilters()
  const toolbar = `
    <div class="filter-bar">
      <div class="segmented" role="group" aria-label="按状态筛选">${DELIVERY_STATUS_FILTERS.map(([value, label]) => `<button type="button" class="${state.deliveryStatus === value ? 'active' : ''}" data-action="delivery-status" data-status="${value}" aria-pressed="${state.deliveryStatus === value}">${label}</button>`).join('')}</div>
      <button type="button" class="button secondary small filter-toggle ${state.deliveryFiltersOpen ? 'open' : ''}" data-action="toggle-delivery-filters" aria-expanded="${state.deliveryFiltersOpen}">${icon('filter')}筛选${active ? `<b>${active}</b>` : ''}</button>
    </div>
    <div class="filter-panel" ${state.deliveryFiltersOpen ? '' : 'hidden'}>
      <label class="mini-field"><span>路由</span><select class="delivery-filter" data-filter="route_id">${option('', '全部路由', filters.route_id)}${routeOptions}${filters.route_id && !(state.config.routes || []).some(route => route.route_id === filters.route_id) ? option(filters.route_id, filters.route_id, filters.route_id) : ''}</select></label>
      <label class="mini-field"><span>渠道</span><select class="delivery-filter" data-filter="channel_name">${option('', '全部渠道', filters.channel_name)}${channelOptions}</select></label>
      <label class="mini-field"><span>失败原因</span><input class="delivery-filter" data-filter="error" value="${escapeHtml(filters.error)}" placeholder="包含关键词，回车搜索"></label>
      <div class="mini-field wide"><span>时间范围</span><div class="range-row"><div class="chips">${rangeChip('today', '今天')}${rangeChip('7d', '近 7 天')}${rangeChip('30d', '近 30 天')}${rangeChip('', '不限')}</div><div class="date-range"><input type="date" class="delivery-filter" data-filter="date_from" value="${escapeHtml(filters.date_from)}" aria-label="开始日期"><span>至</span><input type="date" class="delivery-filter" data-filter="date_to" value="${escapeHtml(filters.date_to)}" aria-label="结束日期"></div></div></div>
      ${active ? '<button type="button" class="text-link clear-filters" data-action="clear-delivery-filters">清除筛选</button>' : ''}
    </div>
    <p class="result-meta">共 ${formatNumber(deliveries.length)} 条${deliveries.length >= 300 ? '（最多显示最近 300 条）' : ''}</p>`
  if (!deliveries.length) return toolbar + emptyState('history', state.query || active || state.deliveryStatus ? '没有匹配的投递记录' : '暂无投递记录', state.query || active || state.deliveryStatus ? '调整筛选条件后再试' : '新通知进入队列后会显示在这里')
  const controls = deliveries.length > DELIVERY_BATCH_SIZE ? `<div class="delivery-history-actions">${state.deliveryVisible < deliveries.length ? '<button class="button secondary" data-action="load-more-deliveries">加载更多</button>' : ''}${state.deliveryVisible > DELIVERY_BATCH_SIZE ? '<button class="button secondary" data-action="collapse-deliveries">收起历史</button>' : ''}</div>` : ''
  return `${toolbar}<div class="table-wrap"><table class="data-table delivery-table"><thead><tr><th>消息</th><th>路由 → 渠道</th><th>状态</th><th>尝试</th><th>时间</th><th><span class="sr-only">操作</span></th></tr></thead><tbody>${visible.map(item => `
    <tr class="clickable" data-action="delivery-detail" data-id="${item.id}"><td class="cell-primary" data-label="消息"><div class="cell-title"><strong class="truncate">${escapeHtml(item.title || '无标题')}</strong>${item.status === 'failed' || item.status === 'retry' ? `<small class="truncate error-text">${escapeHtml(item.last_error || '发送失败')}</small>` : `<small class="truncate">${escapeHtml(item.content || '')}</small>`}</div></td><td data-label="链路"><span class="truncate">${escapeHtml(item.route_name)} → ${escapeHtml(item.channel_name)}</span></td><td data-label="状态"><span class="status-badge ${escapeHtml(item.status)}">${escapeHtml(statusText(item.status))}</span></td><td data-label="尝试" class="num">${escapeHtml(item.attempts || 0)}</td><td data-label="时间" title="${escapeHtml(formatDate(item.updated_at || item.outbox_created_at))}">${escapeHtml(relativeTime(item.updated_at || item.outbox_created_at))}</td><td class="cell-actions" data-label="操作"><div class="inline-actions">${item.status === 'failed' ? `<button class="icon-button" data-action="retry-delivery" data-id="${item.id}" aria-label="重新发送" title="重新发送">${icon('refresh')}</button>` : ''}<span class="row-chevron">${icon('chevron')}</span></div></td></tr>`).join('')}</tbody></table></div>`
    + controls
}

export const deliveryActions = {
  'retry-delivery': async target => {
    await api(`/api/admin/deliveries/${target.dataset.id}/retry`, { method: 'POST' })
    toast('已重新加入发送队列')
    return renderPage()
  },
  'delivery-detail': target => openDeliveryDetail(state.deliveries.find(item => String(item.id) === String(target.dataset.id))),
  'delivery-status': target => {
    state.deliveryStatus = target.dataset.status || ''
    return renderPage()
  },
  'toggle-delivery-filters': () => {
    state.deliveryFiltersOpen = !state.deliveryFiltersOpen
    return renderCurrent()
  },
  'delivery-range': target => {
    const days = { today: 0, '7d': 6, '30d': 29 }[target.dataset.range]
    state.deliveryFilters.date_from = days == null ? '' : localDate(days)
    state.deliveryFilters.date_to = ''
    return renderPage()
  },
  'clear-delivery-filters': () => {
    state.deliveryFilters = { route_id: '', channel_name: '', error: '', date_from: '', date_to: '' }
    return renderPage()
  },
  'load-more-deliveries': () => {
    state.deliveryVisible += DELIVERY_BATCH_SIZE
    return renderCurrent()
  },
  'collapse-deliveries': () => {
    state.deliveryVisible = DELIVERY_BATCH_SIZE
    return renderCurrent()
  },
}

export default {
  onEnter: enterDeliveries,
  render: renderDeliveries,
  actions: deliveryActions,
}
