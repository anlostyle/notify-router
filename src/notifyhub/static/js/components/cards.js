import { icon, escapeHtml } from '../core/dom.js'

export function statCard(label, value, foot, iconName, accent, extra = '') {
  return `<article class="stat-card accent-${accent}"><div class="stat-top"><span>${label}</span><span class="stat-icon">${icon(iconName)}</span></div><div class="stat-value">${escapeHtml(value)}</div><div class="stat-foot">${escapeHtml(foot)}</div>${extra}</article>`
}

export function sparkline(values) {
  if (values.length < 2) return ''
  const max = Math.max(1, ...values)
  const step = 100 / (values.length - 1)
  const points = values.map((value, index) => `${(index * step).toFixed(1)},${(30 - value / max * 26 - 2).toFixed(1)}`).join(' ')
  return `<svg class="sparkline" viewBox="0 0 100 30" preserveAspectRatio="none" aria-hidden="true"><polyline points="${points}"/></svg>`
}

export function formatNumber(value) {
  return Number(value || 0).toLocaleString('zh-CN')
}

export function relativeTime(value) {
  if (!value) return '—'
  const date = new Date(String(value).replace(' ', 'T'))
  if (Number.isNaN(date.getTime())) return String(value)
  const seconds = Math.round((Date.now() - date.getTime()) / 1000)
  if (seconds < 45) return '刚刚'
  if (seconds < 3600) return `${Math.round(seconds / 60)} 分钟前`
  if (seconds < 86400) return `${Math.round(seconds / 3600)} 小时前`
  if (seconds < 86400 * 7) return `${Math.round(seconds / 86400)} 天前`
  return date.toLocaleDateString('zh-CN')
}
