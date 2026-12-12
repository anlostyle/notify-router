import { icon, escapeHtml, statusText } from '../core/dom.js'
import { state } from '../core/state.js'
import { statCard, sparkline, formatNumber, relativeTime } from '../components/cards.js'
import { openDeliveryDetail } from '../components/delivery_detail.js'

/** 渲染系统看板页面。 */
export function renderDashboard() {
  const stats = state.status.stats || {}
  const queue = stats.queue || {}
  const trend = stats.trend || []
  const deliveries = state.status.deliveries || []
  const waiting = (queue.pending || 0) + (queue.retry || 0) + (queue.processing || 0)
  const maxValue = Math.max(1, ...trend.map(row => Number(row.success || 0) + Number(row.failed || 0)))
  const chart = trend.length ? `<div class="chart">${trend.map(row => {
    const success = Number(row.success || 0) ? Math.max(2, Number(row.success) / maxValue * 100) : 0
    const failed = Number(row.failed || 0) ? Math.max(3, Number(row.failed) / maxValue * 100) : 0
    return `<div class="bar-group" title="${escapeHtml(row.date)} · 成功 ${row.success} · 失败 ${row.failed}">${success ? `<i class="bar" style="height:${success}%"></i>` : ''}${failed ? `<i class="bar failed" style="height:${failed}%"></i>` : ''}<span class="bar-label">${escapeHtml(String(row.date).slice(5))}</span></div>`
  }).join('')}</div>` : `<div class="chart-empty">${icon('send')}<div><strong>还没有投递数据</strong><p>发送一条测试通知，趋势会从今天开始记录</p></div><a class="button secondary small" href="#channels">去测试渠道</a></div>`
  const activity = deliveries.slice(0, 7).map(item => `
    <button class="activity-item" type="button" data-action="dashboard-delivery" data-id="${escapeHtml(item.id)}">
      <span class="activity-icon ${escapeHtml(item.status)}">${icon(item.status === 'sent' ? 'check' : item.status === 'failed' ? 'alert' : 'refresh')}</span>
      <span class="activity-main"><strong>${escapeHtml(item.title || '无标题通知')}</strong><small>${escapeHtml(item.route_name)} → ${escapeHtml(item.channel_name)}</small></span>
      <span class="activity-time">${escapeHtml(relativeTime(item.updated_at || item.outbox_created_at))}</span>
    </button>`).join('') || '<div class="panel-empty">还没有投递记录</div>'
  const channelStates = new Map((stats.channel_states || []).map(item => [item.channel_name, item]))
  const channels = (state.config.channels || []).map(channel => {
    const latest = channelStates.get(channel.name)
    const disabled = channel.enabled === false
    const status = disabled ? 'inactive' : latest?.status || 'idle'
    const label = disabled ? '已停用' : latest ? statusText(latest.status) : '暂无投递'
    return `<a class="health-item" href="#channels" title="${escapeHtml(latest?.last_error || '')}"><span class="health-dot ${escapeHtml(status)}"></span><span class="health-name">${escapeHtml(channel.name)}</span><span class="health-meta">${escapeHtml(label)}${latest ? ` · ${escapeHtml(relativeTime(latest.updated_at))}` : ''}</span></a>`
  }).join('')
  const rate = stats.success_rate
  const notice = state.status.password_change_required ? `<div class="notice warn">${icon('alert')}<div><strong>仍在使用默认管理员密码</strong><p>请尽快修改，避免他人进入管理后台。</p></div><button class="button secondary small" data-action="change-password">立即修改</button></div>` : ''
  return `
    ${notice}
    <div class="stats-grid">
      ${statCard('累计投递', formatNumber(stats.total || 0), `成功 ${formatNumber(stats.success || 0)} · 失败 ${formatNumber(stats.failed || 0)}`, 'send', 'purple', sparkline(trend.map(row => Number(row.success || 0) + Number(row.failed || 0))))}
      ${statCard('成功率', rate == null ? '—' : `${rate}%`, rate == null ? '暂无投递记录' : '按全部历史投递计算', 'check', 'green')}
      ${statCard('今日消息', formatNumber((stats.today?.success || 0) + (stats.today?.failed || 0)), stats.today?.failed ? `失败 ${stats.today.failed} 条` : '今日暂无失败', 'bell', 'blue')}
      ${statCard('等待处理', formatNumber(waiting), waiting ? `重试 ${queue.retry || 0} · 发送中 ${queue.processing || 0}` : '队列已清空', 'refresh', waiting ? 'orange' : 'muted')}
    </div>
    <div class="dashboard-grid">
      <section class="panel"><header class="panel-header"><div><h2>投递趋势</h2><p>${trend.length ? `最近 ${trend.length} 个有记录的日期` : '按日统计成功与失败'}</p></div><div class="chart-legend"><span><i></i>成功</span><span class="failed"><i></i>失败</span></div></header><div class="panel-body">${chart}</div></section>
      <section class="panel"><header class="panel-header"><div><h2>最近活动</h2><p>点击查看投递详情</p></div><a href="#deliveries" class="text-link">全部 ${icon('chevron')}</a></header><div class="panel-body activity-list">${activity}</div></section>
    </div>
    ${channels ? `<section class="panel channel-health"><header class="panel-header"><div><h2>渠道状态</h2><p>每个渠道最近一次投递结果</p></div></header><div class="panel-body health-grid">${channels}</div></section>` : ''}`
}

export const dashboardActions = {
  'dashboard-delivery': target => openDeliveryDetail((state.status.deliveries || []).find(item => String(item.id) === String(target.dataset.id))),
}

export default {
  render: renderDashboard,
  actions: dashboardActions,
}
