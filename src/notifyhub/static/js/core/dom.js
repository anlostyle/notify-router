export const $ = (selector, root = document) => root.querySelector(selector)

export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)]

export function icon(name) {
  return `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`
}

export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[char])
}

export function formatDate(value) {
  if (!value) return '—'
  const date = new Date(String(value).replace(' ', 'T'))
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false })
}

export function statusText(status) {
  return ({ sent: '已送达', failed: '失败', retry: '等待重试', pending: '排队中', processing: '发送中' })[status] || status || '未知'
}
