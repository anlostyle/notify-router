import { $, icon, escapeHtml } from '../core/dom.js'
import { DEFAULT_TEMPLATE_TYPE, TEMPLATE_EVENT_GROUPS } from '../core/constants.js'
import { state, matches } from '../core/state.js'
import { api } from '../core/api.js'
import { saveTemplates } from '../core/navigation.js'
import { toast } from '../components/toast.js'
import { openModal, confirmModal } from '../components/modal.js'
import { formField, emptyState, templateEventOptions } from '../components/forms.js'

const TEMPLATE_PREVIEW_EXAMPLES = {
  'Emby.PlaybackStart': {
    event_label: '开始播放', media_info: '媒体：4K HEVC', file_info: '文件：电影 | 12.8 GB | MKV', progress_bar: '●●●●●●●●●●●●●○○○○○○○○○○○○○○', progress_text: '进度：50.00% | 余60分钟 | 共120分钟 | 直接播放', device_play_info: '设备：Emby | 客厅电视 | 家庭影院',
  },
  'Emby.PlaybackEnd': {
    event_label: '停止播放', media_info: '媒体：4K HEVC', file_info: '文件：电影 | 12.8 GB | MKV', progress_bar: '●●●●●●●●●●●●●●●●●●●●●○○○○○○', progress_text: '进度：78.00% | 余26分钟 | 共120分钟', device_play_info: '设备：Emby | 客厅电视 | 家庭影院',
  },
  'Emby.LibraryNewMovie': {
    event_label: '入库', date_text: '入库：2026-09-02 星期三 18:00:00', premiere_text: '首映：2025-08-20', media_info: '媒体：4K HEVC', server_info: '设备：家庭影院 | 4.8.0', film_info: '影片：2025 | 8.6 | 剧情·科幻', overview_text: '简介：这是一段示例影片简介。',
  },
  'Emby.LibraryNewSeries': {
    event_label: '入库', item_type_name: '剧集', item_name: '示例剧集', episode_count: '12', date_text: '入库：2026-09-02 星期三 18:00:00', premiere_text: '首映：2025-08-20', server_info: '设备：家庭影院 | 4.8.0', film_info: '影片：2025 | 9.0 | 剧情·科幻', overview_text: '简介：这是一段示例剧集简介。',
  },
}

const TEMPLATE_PREVIEW_DEFAULTS = {
  notification_title: '用户开始播放：示例电影', content: '媒体库：电影 · 设备：手机', event_code: 'playback.start', event_label: '开始播放', event: '开始播放', username: '用户', user: '用户', title: '示例电影', item_name: '示例电影', item_type_name: '电影', item_type: 'Movie', year: '2025', year_label: '(2025)', genres: '剧情、科幻', genres_text: '剧情·科幻', overview: '这是一段示例简介。', server_name: '家庭影院', server_version: '4.8.0', server_info: '设备：家庭影院 | 4.8.0', device: '手机客户端', device_name: '手机客户端', client: 'Emby', size: '2 GB', container: 'H264', bitrate: '8', progress_bar: '●●●●●●●●●●●●●○○○○○○○○○○○○○○', progress_text: '进度：50%', position: '00:30:00', runtime: '01:00:00', play_method: '直接播放', media_info: '媒体：H264', file_info: '文件：电影 | 2 GB | MKV', date_text: '时间：2026-09-02 星期三 18:00:00', premiere_text: '首映：2025-08-20', device_play_info: '设备：Emby | 客厅电视 | 家庭影院', address_info: '地址：192.0.2.1 | 本地网络', film_info: '影片：2025 | 8.6 | 剧情·科幻', people_text: '演员：示例演员', overview_text: '简介：这是一段示例简介。', machine_name: 'PVE节点', task_type: '备份', task_status: '成功', datastore_name: 'local', total_time: '3秒', total_size: '1 GB', job_id: 'daily', removed_garbage: '200 MB', update_title: 'Watchtower 更新', update_content: '发现 1 个镜像更新', updated_image_count: '1', updated_image_list: 'example/app:latest',
}

function renderTemplateExample(value, type) {
  const examples = { ...TEMPLATE_PREVIEW_DEFAULTS, ...(TEMPLATE_PREVIEW_EXAMPLES[type] || {}) }
  return String(value || '')
    .replace(/{{\s*\[([^\]]+)]\s*\|\s*select\s*\|\s*join\(['"]\\n['"]\)\s*}}/g, (_, names) => names.split(',').map(name => examples[name.trim()] || '').filter(Boolean).join('\n'))
    .replace(/{{\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*}}/g, (_, name) => examples[name] ?? `{{ ${name} }}`)
    .replace(/{%[^%]*%}/g, '')
}

function templateEventLabel(type) {
  for (const group of TEMPLATE_EVENT_GROUPS) {
    const found = group.values.find(([value]) => value === type)
    if (found) return found[1]
  }
  const registered = (state.eventTypes || []).find(item => item.value === type)
  if (registered?.label) return String(registered.label).replace(/^[^·:]+\s*[·:]\s*/, '')
  return ''
}

/** 渲染通知模板列表页面。 */
export function renderTemplates() {
  const templates = state.templates.filter(item => matches(item.name, item.type, templateEventLabel(item.type), item.description, item.title, item.content))
  if (!templates.length) return emptyState('file', state.query ? '没有匹配的通知模板' : '还没有通知模板', state.query ? '请尝试其他关键词' : '创建模板统一管理消息格式')
  const groups = new Map()
  for (const template of templates) {
    const type = String(template.type || '')
    const group = type && type !== DEFAULT_TEMPLATE_TYPE && type.includes('.') ? type.split('.', 1)[0] : '通用'
    if (!groups.has(group)) groups.set(group, [])
    groups.get(group).push(template)
  }
  const card = template => {
    const label = templateEventLabel(template.type)
    const identifier = /^[\w.-]+$/.test(template.name || '')
    const title = identifier && label ? label : template.name
    const subtitle = identifier && label ? template.name : (label || template.type || '通用模板')
    const previewTitle = renderTemplateExample(template.title, template.type) || '无标题'
    const previewContent = renderTemplateExample(template.content, template.type) || template.description || '暂无内容'
    return `<article class="entity-card template-card"><div class="entity-head"><div class="entity-title"><h3>${escapeHtml(title)}</h3><p class="${identifier ? 'mono' : ''}">${escapeHtml(subtitle)}</p></div><div class="inline-actions"><button class="icon-button" data-action="edit-template" data-name="${escapeHtml(template.name)}" aria-label="编辑">${icon('edit')}</button><button class="icon-button danger" data-action="delete-template" data-name="${escapeHtml(template.name)}" aria-label="删除">${icon('trash')}</button></div></div><div class="message-preview"><strong>${escapeHtml(previewTitle)}</strong><p>${escapeHtml(previewContent)}</p></div></article>`
  }
  return [...groups].map(([group, items]) => `<section class="entity-group"><h2 class="group-title">${escapeHtml(group)}<span>${items.length}</span></h2><div class="entity-grid">${items.map(card).join('')}</div></section>`).join('')
}

function openTemplateForm(template = null) {
  const original = template ? structuredClone(template) : { name: '', type: '', description: '', title: '{{ title }}', content: '{{ content }}' }
  const selectedType = original.type || DEFAULT_TEMPLATE_TYPE
  const knownType = selectedType === DEFAULT_TEMPLATE_TYPE || state.eventTypes.some(item => item.value === selectedType)
  const typeOptions = templateEventOptions(selectedType)
  const embyBaseVariables = ['notification_title', 'content', 'event_code', 'event_label', 'event', 'username', 'user', 'user_data', 'item', 'item_data', 'item_type', 'session', 'session_data', 'server', 'server_data', 'payload', 'server_name', 'server_id', 'server_version', 'server_info', 'server_url', 'date', 'date_text', 'remote_ip', 'location', 'address_info', 'client', 'client_version', 'device', 'device_name', 'device_info', 'device_play_info', 'item_url', 'image_url', 'emby_url', 'created_at']
  const embyItemVariables = ['item_type_name', 'item_name', 'title', 'year', 'year_label', 'premiere_date', 'premiere_text', 'score_origin', 'official_rating', 'score_text', 'genres', 'genres_text', 'people', 'people_text', 'overview', 'overview_text', 'container', 'size', 'media_info', 'film_info', 'album_info']
  const embyPlaybackVariables = ['playback', 'playback_data', 'play_state', 'play_method', 'volume', 'position_seconds', 'runtime_seconds', 'position', 'runtime', 'progress_bar', 'progress_text', 'video_stream_title', 'transcoding_info', 'bitrate', 'current_cpu']
  const embyVariables = [...embyBaseVariables, ...embyItemVariables]
  const variableGroups = {
    'Emby.PlaybackStart': [...embyVariables, ...embyPlaybackVariables],
    'Emby.PlaybackPause': [...embyVariables, ...embyPlaybackVariables],
    'Emby.PlaybackUnpause': [...embyVariables, ...embyPlaybackVariables],
    'Emby.PlaybackEnd': [...embyVariables, ...embyPlaybackVariables],
    'Emby.LibraryNewMovie': [...embyVariables, 'episode_count'],
    'Emby.LibraryNewSeries': [...embyVariables, 'episode_count'],
    'Emby.LibraryNewAudio': [...embyVariables],
    'Emby.LibraryDeleted': [...embyVariables, 'item_path', 'path_text'],
    'Emby.UserAuthenticated': [...embyBaseVariables],
    'Emby.UserAuthenticationFailed': [...embyBaseVariables],
    'Emby.PluginInstalled': [...embyBaseVariables, 'plugin_name', 'plugin_version', 'plugin_info', 'plugin_version_text'],
    'Emby.PluginUninstalled': [...embyBaseVariables, 'plugin_name', 'plugin_version', 'plugin_info', 'plugin_version_text'],
    'Emby.IntroskipUpdate': [...embyVariables],
    'Emby.ItemMarkedPlayed': [...embyVariables, 'is_favorite'],
    'Emby.ItemMarkedUnplayed': [...embyVariables, 'is_favorite'],
    'Emby.ItemRated': [...embyVariables, 'is_favorite'],
    'Emby.SystemStartup': [...embyBaseVariables],
    'Emby.SystemUpdateAvailable': [...embyBaseVariables, 'new_version', 'current_version_text', 'new_version_text'],
  }
  const variablesForType = type => {
    if (variableGroups[type]) return variableGroups[type]
    if (String(type).startsWith('PVE.')) return ['machine_name', 'task_type', 'task_status', 'datastore_name', 'total_time', 'total_size', 'job_id', 'details', 'index_file_count', 'removed_garbage', 'original_data_usage', 'on_disk_usage', 'deduplication_factor']
    if (String(type).startsWith('Watchtower.')) return ['update_title', 'update_content', 'server_name', 'updated_image_count', 'updated_image_list']
    return ['notification_title', 'content', 'event_code', 'event_label', 'event', 'payload']
  }
  openModal({
    eyebrow: template ? '编辑通知模板' : '新增通知模板', title: template ? original.name : '创建通知模板', wide: true,
    body: `<div class="dialog-grid"><div><div class="field-row">${formField('name', '模板名称', 'text', original.name, '例如：短信通知')}<label class="field"><span>事件类型</span><select name="type_choice">${typeOptions}<option value="__custom__" ${knownType ? '' : 'selected'}>自定义事件类型</option></select><input name="type_custom" type="text" value="${escapeHtml(knownType ? '' : original.type)}" placeholder="例如：MyService.Alert" autocomplete="off" ${knownType ? 'hidden' : ''}><small>内置事件按模块分组显示；也可以选择“自定义事件类型”手动输入。</small></label></div>${formField('description', '模板说明', 'text', original.description || '', '说明这个模板的使用场景')}${formField('title', '通知标题', 'textarea', original.title || '')}${formField('content', '通知内容', 'textarea', original.content || '')}<p class="form-note">保持现有 Jinja 模板变量不变，例如 <code>{{ device_name }}</code>。变量由实际推送来源填充。</p></div><aside class="preview-pane"><p class="eyebrow">News 实时预览</p><div class="news-preview"><div class="news-image">${icon('bell')}</div><div class="news-copy"><h3 id="preview-title">${escapeHtml(renderTemplateExample(original.title, selectedType) || '通知标题')}</h3><p id="preview-content">${escapeHtml(renderTemplateExample(original.content, selectedType) || '通知内容')}</p></div></div><p class="preview-note">这是企业微信 News 卡片的内容结构预览；图片和链接来自路由或推送请求。</p></aside></div>`,
    onSubmit: async form => {
      const data = new FormData(form)
      const name = String(data.get('name') || '').trim()
      const typeChoice = String(data.get('type_choice') || '')
      const type = typeChoice === '__custom__' ? String(data.get('type_custom') || '').trim() : typeChoice
      if (!name) throw new Error('请输入模板名称')
      if (!type) throw new Error('请选择已注册事件类型，或选择自定义后输入类型')
      if (state.templates.some(item => item.name === name && item.name !== template?.name)) throw new Error('模板名称已存在')
      const next = { ...original, name, type, description: String(data.get('description') || '').trim(), title: String(data.get('title') || ''), content: String(data.get('content') || '') }
      const templates = [...state.templates]
      const index = templates.findIndex(item => item.name === template?.name)
      if (index >= 0) templates[index] = next
      else templates.push(next)
      const routes = (state.config.routes || []).map(route => template && template.name !== name ? { ...route, bind_template: (route.bind_template || []).map(item => item === template.name ? name : item) } : route)
      if (template && template.name !== name) await api('/api/admin/config', { method: 'PUT', body: JSON.stringify({ ...state.config, routes }) })
      await saveTemplates(templates, template ? '模板已更新' : '模板已创建')
    },
  })
  const typeChoice = $('#modal-body select[name="type_choice"]')
  const customType = $('#modal-body input[name="type_custom"]')
  const variableHost = Object.assign(document.createElement('div'), { className: 'template-variable-host' })
  $('#modal-body .field-row').after(variableHost)
  let activeEditor = $('#modal-body textarea[name="content"]')
  let activeSelection = { start: activeEditor.selectionStart || 0, end: activeEditor.selectionEnd || 0 }
  const refreshVariableHelper = type => {
    const variableNames = variablesForType(type)
    variableHost.innerHTML = `<div class="variable-helper"><div class="helper-heading"><strong>可用变量</strong><small>点击插入到当前编辑框 · ${escapeHtml(type || '自定义事件')}</small></div><div class="variable-list">${variableNames.map(name => `<button type="button" class="variable-chip" data-variable="${escapeHtml(name)}">{{ ${escapeHtml(name)} }}</button>`).join('')}</div></div>`
    variableHost.querySelectorAll('[data-variable]').forEach(button => button.addEventListener('click', () => {
      const field = activeEditor || $('#modal-body textarea[name="content"]')
      const value = `{{ ${button.dataset.variable} }}`
      const start = activeEditor === field ? activeSelection.start : field.value.length
      const end = activeEditor === field ? activeSelection.end : start
      field.value = field.value.slice(0, start) + value + field.value.slice(end)
      field.focus(); field.selectionStart = field.selectionEnd = start + value.length
      activeSelection = { start: start + value.length, end: start + value.length }
      field.dispatchEvent(new Event('input'))
    }))
  }
  const trackEditor = event => {
    activeEditor = event.currentTarget
    activeSelection = { start: activeEditor.selectionStart || 0, end: activeEditor.selectionEnd || 0 }
  }
  $('#modal-body').querySelectorAll('textarea[name="title"], textarea[name="content"]').forEach(field => {
    field.addEventListener('focus', trackEditor)
    field.addEventListener('select', trackEditor)
    field.addEventListener('click', trackEditor)
    field.addEventListener('input', trackEditor)
    field.addEventListener('keyup', trackEditor)
  })
  refreshVariableHelper(typeChoice.value === '__custom__' ? customType.value : typeChoice.value)
  typeChoice.addEventListener('change', () => {
    const custom = typeChoice.value === '__custom__'
    customType.hidden = !custom
    if (!custom && typeChoice.value) customType.value = typeChoice.value
    refreshVariableHelper(custom ? customType.value : typeChoice.value)
    updatePreview()
  })
  customType.addEventListener('input', () => { refreshVariableHelper(customType.value); updatePreview() })
  const updatePreview = () => {
    const type = typeChoice.value === '__custom__' ? customType.value : typeChoice.value
    $('#preview-title').textContent = renderTemplateExample($('#modal-body [name="title"]').value, type) || '通知标题'
    $('#preview-content').textContent = renderTemplateExample($('#modal-body [name="content"]').value, type) || '通知内容'
  }
  $('#modal-body [name="title"]').addEventListener('input', updatePreview)
  $('#modal-body [name="content"]').addEventListener('input', updatePreview)
  updatePreview()
}

export const templateActions = {
  'add-template': () => openTemplateForm(),
  'edit-template': target => openTemplateForm(state.templates.find(item => item.name === target.dataset.name)),
  'delete-template': target => {
    const name = target.dataset.name
    const routes = (state.config.routes || []).filter(route => (route.bind_template || []).includes(name))
    if (routes.length) return toast('无法删除正在使用的模板', `仍被 ${routes.map(item => item.route_name).join('、')} 使用`, 'error')
    return confirmModal('删除通知模板', `确定删除“${name}”吗？`, async () => saveTemplates(state.templates.filter(item => item.name !== name), '模板已删除'), true)
  },
}

export default {
  render: renderTemplates,
  actions: templateActions,
}
