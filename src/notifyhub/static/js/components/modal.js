import { $, escapeHtml } from '../core/dom.js'
import { state } from '../core/state.js'

export function stopPluginLogRefresh() {
  if (!state.pluginLogTimer) return
  clearInterval(state.pluginLogTimer)
  state.pluginLogTimer = null
}

export function openModal({ eyebrow = '通知管理', title, body, submitText = '保存', wide = false, noSubmit = false, onSubmit = null }) {
  stopPluginLogRefresh()
  state.modalRevision += 1
  const modal = $('#modal')
  if (!modal.open) state.modalReturnFocus = document.activeElement
  modal.classList.toggle('wide', wide)
  $('#modal-eyebrow').textContent = eyebrow
  $('#modal-title').textContent = title
  $('#modal-body').innerHTML = body
  $('#modal-submit').textContent = submitText
  $('#modal-submit').classList.add('primary')
  $('#modal-submit').classList.remove('danger')
  $('#modal-submit').hidden = noSubmit
  $('#modal-footer [data-action="close-modal"]').textContent = noSubmit ? '关闭' : '取消'
  state.modalSubmit = onSubmit
  if (!modal.open) modal.showModal()
  requestAnimationFrame(() => $('#modal-body input:not([type="hidden"]), #modal-body select, #modal-body textarea, #modal-submit')?.focus())
}

export function closeModal() {
  const modal = $('#modal')
  if (modal.open) modal.close()
  stopPluginLogRefresh()
  state.modalSubmit = null
}

export function confirmModal(title, message, action, danger = false) {
  openModal({
    eyebrow: danger ? '危险操作' : '请确认',
    title,
    body: `<div class="form-note">${escapeHtml(message)}</div>`,
    submitText: danger ? '确认删除' : '确认',
    onSubmit: action,
  })
  $('#modal-submit').classList.toggle('danger', danger)
  $('#modal-submit').classList.toggle('primary', !danger)
}
