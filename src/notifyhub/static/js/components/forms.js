import { escapeHtml, icon } from '../core/dom.js'
import { CHANNEL_TYPES, DEFAULT_TEMPLATE_TYPE, TEMPLATE_EVENT_GROUPS } from '../core/constants.js'
import { state } from '../core/state.js'

export function typeInfo(type) {
  return CHANNEL_TYPES[type] || { label: type || '未知类型', short: String(type || '?').slice(0, 2).toUpperCase(), fields: [] }
}

export function templateEventOptions(selectedType) {
  const registered = new Map((state.eventTypes || []).map(item => [String(item.value), item]))
  const groups = TEMPLATE_EVENT_GROUPS.map(group => ({ label: group.label, values: group.values.slice() }))
  const assigned = new Set()

  for (const group of groups) {
    group.values = group.values.filter(([value]) => value === DEFAULT_TEMPLATE_TYPE || registered.has(value))
    group.values.forEach(([value]) => assigned.add(value))
  }

  // Keep newly registered plugin/native events available without flattening the built-in groups.
  for (const item of registered.values()) {
    const value = String(item.value || '')
    if (!value || assigned.has(value)) continue
    const groupName = value.split('.', 1)[0]
    let group = groups.find(entry => entry.label === groupName)
    const rawLabel = String(item.label || value)
    const label = rawLabel.startsWith(`${groupName} · `) ? rawLabel.slice(groupName.length + 3) : rawLabel.startsWith(`${groupName}:`) ? rawLabel.slice(groupName.length + 1).trim() : rawLabel
    if (!group) {
      group = { label: groupName || '其他', values: [] }
      groups.push(group)
    }
    group.values.push([value, label])
    assigned.add(value)
  }

  const options = groups.map(group => {
    const values = group.values.map(([value, label]) => `<option value="${escapeHtml(value)}" ${selectedType === value ? 'selected' : ''}>${escapeHtml(label)}</option>`).join('')
    return values ? `<optgroup label="${escapeHtml(group.label)}">${values}</optgroup>` : ''
  }).join('')
  return options
}

export function maskSecret(value) {
  const text = String(value || '')
  if (!text) return '未配置'
  return `已设置 ··${text.slice(-4)}`
}

export function emptyState(iconName, title, description) {
  return `<div class="empty-state">${icon(iconName)}<div><h3>${escapeHtml(title)}</h3><p>${escapeHtml(description)}</p></div></div>`
}

export function errorState(message) {
  return `<div class="empty-state error-state">${icon('alert')}<div><h3>数据加载失败</h3><p>${escapeHtml(message || '无法连接 Notify 服务')}</p><button class="button secondary small" data-action="reload-data">${icon('refresh')}重新加载</button></div></div>`
}

export function formField(name, label, type = 'text', value = '', placeholder = '', hint = '', options = []) {
  const safeValue = value ?? ''
  const note = hint
  let control
  if (type === 'checkbox') {
    control = `<label class="check-field"><input name="${escapeHtml(name)}" type="checkbox" ${value ? 'checked' : ''}><span>${escapeHtml(note || label)}</span></label>`
    return `<div class="field"><span>${escapeHtml(label)}</span>${control}</div>`
  }
  if (type === 'textarea') {
    control = `<textarea name="${escapeHtml(name)}" placeholder="${escapeHtml(placeholder)}">${escapeHtml(safeValue)}</textarea>`
  } else if (type === 'select') {
    control = `<select name="${escapeHtml(name)}">${options.map(([optionValue, optionLabel]) => `<option value="${escapeHtml(optionValue)}" ${String(safeValue) === String(optionValue) ? 'selected' : ''}>${escapeHtml(optionLabel)}</option>`).join('')}</select>`
  } else {
    const inputType = type === 'password' ? 'text' : type
    control = `<input name="${escapeHtml(name)}" type="${escapeHtml(inputType)}" value="${escapeHtml(safeValue)}" placeholder="${escapeHtml(placeholder)}" autocomplete="off">`
  }
  return `<label class="field"><span>${escapeHtml(label)}</span>${control}${note ? `<small>${escapeHtml(note)}</small>` : ''}</label>`
}

export function passwordField(name, label, autocomplete) {
  return `<label class="field"><span>${escapeHtml(label)}</span><input name="${escapeHtml(name)}" type="password" autocomplete="${escapeHtml(autocomplete)}" required></label>`
}
