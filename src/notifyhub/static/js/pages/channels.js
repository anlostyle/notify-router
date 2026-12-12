import { $, icon, escapeHtml, statusText } from '../core/dom.js'
import { CHANNEL_TYPES } from '../core/constants.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { currentPage, loadCore, renderCurrent, saveConfig } from '../core/navigation.js'
import { toast } from '../components/toast.js'
import { openModal, closeModal, confirmModal } from '../components/modal.js'
import { formField, emptyState, typeInfo } from '../components/forms.js'
import { relativeTime } from '../components/cards.js'

const CHANNEL_COLORS = {
  qywx: '#1f87e8', bark: '#ef4f3d', telegram: '#2aa3dc', discord: '#5865f2', dingtalk: '#1677ff',
  pushdeer: '#e8960c', feishu: '#3370ff', serverchan3: '#16a34a', email: '#ea7a17', webhook: '#8b5cf6',
}

function urlHost(value) {
  if (!value) return ''
  try { return new URL(String(value)).host } catch { return '已配置' }
}

function channelSummary(channel) {
  const config = channel.config || {}
  const configured = value => value ? '已配置' : '未配置'
  switch (channel.type) {
    case 'qywx': return [['接口', config.server_url ? urlHost(config.server_url) : '官方接口'], ['接收', config.touser || '@all'], ['格式', config.is_news === false ? '文本消息' : '图文优先']]
    case 'bark': return [['服务器', urlHost(config.push_url) || '未配置']]
    case 'telegram': return [['Chat ID', config.chat_id || '未配置']]
    case 'discord': return [['Webhook', configured(config.webhook_url)]]
    case 'dingtalk': return [['机器人', configured(config.access_token || config.webhook_url)]]
    case 'pushdeer': return [['服务器', urlHost(config.server_url) || '官方服务']]
    case 'feishu': return [['接收', config.receive_id ? `${config.receive_id_type || 'open_id'} · ${config.receive_id}` : '未配置']]
    case 'serverchan3': return [['SendKey', configured(config.send_key)]]
    case 'email': return [['发件', config.from_email || config.username || '未配置'], ['收件', config.to_email || '未配置']]
    case 'webhook': return [['地址', urlHost(config.url || config.webhook_url) || '未配置']]
    default: return Object.keys(config).length ? [['配置', `${Object.keys(config).length} 项`]] : []
  }
}

/** 渲染通知渠道列表页面。 */
export function renderChannels() {
  const latest = new Map((state.status.stats?.channel_states || []).map(item => [item.channel_name, item]))
  const channels = (state.config.channels || []).filter(item => matches(item.name, item.type, typeInfo(item.type).label, item.config?.server_url, item.config?.touser))
  if (!channels.length) return emptyState('bell', state.query ? '没有匹配的通知渠道' : '还没有通知渠道', state.query ? '请尝试其他关键词' : '创建第一个渠道开始发送消息')
  const usage = new Map()
  for (const route of state.config.routes || []) for (const name of route.channel_name || []) usage.set(name, (usage.get(name) || 0) + 1)
  return `<div class="entity-grid">${channels.map(channel => {
    const type = typeInfo(channel.type)
    const status = latest.get(channel.name)
    const disabled = channel.enabled === false
    const badge = disabled ? '<span class="status-badge inactive">已停用</span>' : status ? `<span class="status-badge ${escapeHtml(status.status)}">${escapeHtml(statusText(status.status))}</span>` : '<span class="status-badge idle">未使用</span>'
    const rows = channelSummary(channel).map(([label, value]) => `<div class="kv-row"><dt>${escapeHtml(label)}</dt><dd title="${escapeHtml(value)}">${escapeHtml(value)}</dd></div>`).join('')
    const routes = usage.get(channel.name) || 0
    const foot = status?.status === 'failed' && status.last_error
      ? `<p class="entity-foot error" title="${escapeHtml(status.last_error)}">${icon('alert')}<span>${escapeHtml(status.last_error)}</span></p>`
      : `<p class="entity-foot">${status ? `最近投递 ${escapeHtml(relativeTime(status.updated_at))}` : '尚无投递记录'} · ${routes ? `${routes} 个路由使用` : '未被路由使用'}</p>`
    return `<article class="entity-card channel-card ${disabled ? 'is-disabled' : ''}">
      <div class="entity-head"><span class="entity-icon brand" style="--brand:${CHANNEL_COLORS[channel.type] || 'var(--primary)'}">${escapeHtml(type.short)}</span><div class="entity-title"><h3>${escapeHtml(channel.name)}</h3><p>${escapeHtml(type.label)}</p></div>${badge}</div>
      <dl class="kv">${rows}</dl>
      ${foot}
      <div class="entity-actions"><button class="button secondary small" data-action="test-channel" data-name="${escapeHtml(channel.name)}">${icon('send')}测试</button><span class="spacer"></span><div class="inline-actions"><button class="icon-button" data-action="edit-channel" data-name="${escapeHtml(channel.name)}" aria-label="编辑">${icon('edit')}</button><button class="icon-button danger" data-action="delete-channel" data-name="${escapeHtml(channel.name)}" aria-label="删除">${icon('trash')}</button></div></div>
    </article>`
  }).join('')}</div>`
}

function openChannelForm(channel = null) {
  const original = channel ? structuredClone(channel) : { name: '', type: 'qywx', config: {} }
  const type = typeInfo(original.type)
  const typeOptions = Object.entries(CHANNEL_TYPES).map(([value, item]) => [value, item.label])
  if (!CHANNEL_TYPES[original.type]) typeOptions.unshift([original.type, original.type])
  const configFields = type.fields.map(([key, label, fieldType = 'text', defaultValue = '', hint = '', options = []]) =>
    formField(`cfg_${key}`, label, fieldType, original.config?.[key] ?? defaultValue, '', hint, options)
  ).join('')
  openModal({
    eyebrow: channel ? '编辑通知渠道' : '新增通知渠道',
    title: channel ? original.name : '创建通知渠道',
    body: `<div class="form-section"><h3 class="form-section-title">基础信息</h3><div class="field-row">${formField('name', '渠道名称', 'text', original.name, '例如：短信转发器')}${formField('type', '渠道类型', 'select', original.type, '', '', typeOptions)}</div></div><div class="form-section"><h3 class="form-section-title">${escapeHtml(type.label)}配置</h3>${configFields || '<p class="form-note">该渠道类型没有预设字段，现有扩展配置会原样保留。</p>'}</div>`,
    onSubmit: async form => {
      const data = new FormData(form)
      const name = String(data.get('name') || '').trim()
      const nextType = String(data.get('type') || '')
      if (!name) throw new Error('请输入渠道名称')
      if ((state.config.channels || []).some(item => item.name === name && item.name !== channel?.name)) throw new Error('渠道名称已存在')
      const config = { ...(original.config || {}) }
      for (const [key, , fieldType = 'text', defaultValue = ''] of (CHANNEL_TYPES[nextType]?.fields || [])) {
        if (fieldType === 'checkbox') {
          config[key] = data.has(`cfg_${key}`)
          continue
        }
        let value = String(data.get(`cfg_${key}`) ?? '').trim()
        if (fieldType === 'number' && value !== '') value = Number(value)
        config[key] = value === '' && defaultValue !== '' ? defaultValue : value
      }
      const channels = [...(state.config.channels || [])]
      const index = channels.findIndex(item => item.name === channel?.name)
      const next = { ...original, name, type: nextType, config }
      if (index >= 0) channels[index] = next
      else channels.push(next)
      const routes = (state.config.routes || []).map(route => channel && channel.name !== name ? { ...route, channel_name: (route.channel_name || []).map(item => item === channel.name ? name : item) } : route)
      await saveConfig({ ...state.config, channels, routes }, channel ? '渠道已更新' : '渠道已创建')
    },
  })
  const typeSelect = $('#modal-body select[name="type"]')
  typeSelect.onchange = () => {
    const draft = { ...original, name: $('#modal-body input[name="name"]').value, type: typeSelect.value, config: {} }
    openChannelForm(draft)
  }
}

function openTestChannel(channel) {
  openModal({
    eyebrow: '连接测试', title: `测试 · ${channel.name}`,
    body: `${formField('title', '通知标题', 'text', 'Notify 测试通知')}${formField('content', '通知内容', 'textarea', '渠道连接正常，这是一条来自 Notify 管理中心的测试消息。')}${formField('push_img_url', '通知图片（可选）', 'url', channel.config?.test_image || '')}${formField('push_link_url', '跳转链接（可选）', 'url', state.config.app?.site_url || '')}`,
    submitText: '发送测试',
    onSubmit: async form => {
      const data = new FormData(form)
      const result = await api(`/api/admin/channels/${encodeURIComponent(channel.name)}/test`, { method: 'POST', body: JSON.stringify({ title: data.get('title'), content: data.get('content'), push_img_url: data.get('push_img_url') || null, push_link_url: data.get('push_link_url') || null, probe: true }) })
      toast(`连接成功 · ${result.elapsed_ms} ms`)
      closeModal()
      setTimeout(async () => { await loadCore(); if (currentPage() === 'channels') renderCurrent() }, 1200)
    },
  })
}

export const channelActions = {
  'add-channel': () => openChannelForm(),
  'edit-channel': target => openChannelForm((state.config.channels || []).find(item => item.name === target.dataset.name)),
  'test-channel': target => openTestChannel((state.config.channels || []).find(item => item.name === target.dataset.name)),
  'delete-channel': target => {
    const name = target.dataset.name
    const routes = (state.config.routes || []).filter(route => (route.channel_name || []).includes(name))
    if (routes.length) return toast('无法删除正在使用的渠道', `仍被 ${routes.map(item => item.route_name).join('、')} 使用`, 'error')
    return confirmModal('删除通知渠道', `确定删除“${name}”吗？此操作不会删除历史投递记录。`, async () => saveConfig({ ...state.config, channels: state.config.channels.filter(item => item.name !== name) }, '渠道已删除'), true)
  },
}

export default {
  render: renderChannels,
  actions: channelActions,
}
