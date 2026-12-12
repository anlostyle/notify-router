import { $, icon, escapeHtml } from '../core/dom.js'

export function toast(title, description = '', type = 'success') {
  const node = document.createElement('div')
  node.className = `toast ${type}`
  node.innerHTML = `<span class="activity-icon ${type === 'error' ? 'failed' : 'sent'}">${icon(type === 'error' ? 'alert' : 'check')}</span><div><strong>${escapeHtml(title)}</strong>${description ? `<small>${escapeHtml(description)}</small>` : ''}</div>`
  $('#toasts').append(node)
  setTimeout(() => node.remove(), 4200)
}

export function delay(milliseconds) {
  return new Promise(resolve => setTimeout(resolve, milliseconds))
}
