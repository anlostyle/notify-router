import { icon, escapeHtml } from '../core/dom.js'
import { state, matches } from '../core/state.js'
import { copyText } from '../core/api.js'
import { saveConfig } from '../core/navigation.js'
import { toast } from '../components/toast.js'
import { openModal, confirmModal } from '../components/modal.js'
import { formField, emptyState } from '../components/forms.js'

/** 渲染通知路由列表页面。 */
export function renderRoutes() {
  const routes = (state.config.routes || []).filter(item => matches(item.route_name, item.route_id, ...(item.channel_name || []), ...(item.bind_template || [])))
  if (!routes.length) return emptyState('route', state.query ? '没有匹配的通知路由' : '还没有通知路由', state.query ? '请尝试其他关键词' : '创建路由，为推送来源分配入口并选择发送渠道')
  return `<div class="table-wrap"><table class="data-table"><thead><tr><th>路由</th><th>发送渠道</th><th>绑定模板</th><th>状态</th><th>操作</th></tr></thead><tbody>${routes.map(route => {
    const templates = route.bind_template || []
    return `
    <tr><td class="cell-primary" data-label="路由"><div class="cell-title"><strong>${escapeHtml(route.route_name)}</strong><small><code class="mono">${escapeHtml(route.route_id)}</code></small></div></td><td data-label="发送渠道"><div class="tag-list">${(route.channel_name || []).map(name => `<span class="tag purple">${escapeHtml(name)}</span>`).join('') || '—'}</div></td><td data-label="绑定模板"><span class="truncate" title="${escapeHtml(templates.join('、'))}">${templates.length ? `${templates.length} 个模板` : '直接透传'}</span></td><td data-label="状态"><span class="status-badge ${route.active === false ? 'inactive' : 'active'}">${route.active === false ? '已停用' : '运行中'}</span></td><td class="cell-actions" data-label="操作"><div class="inline-actions"><button class="icon-button" data-action="copy-route" data-id="${escapeHtml(route.route_id)}" aria-label="复制调用地址" title="复制调用地址">${icon('copy')}</button><button class="icon-button" data-action="edit-route" data-id="${escapeHtml(route.route_id)}" aria-label="编辑">${icon('edit')}</button><button class="icon-button danger" data-action="delete-route" data-id="${escapeHtml(route.route_id)}" aria-label="删除">${icon('trash')}</button></div></td></tr>`
  }).join('')}</tbody></table></div>`
}

function openRouteForm(route = null) {
  const original = route ? structuredClone(route) : { route_id: `route_${Math.random().toString(36).slice(2, 7)}`, route_name: '', channel_name: [], bind_template: [], push_img: '', active: true }
  const channels = (state.config.channels || []).map(channel => `<label class="choice"><input type="checkbox" name="channel_name" value="${escapeHtml(channel.name)}" ${(original.channel_name || []).includes(channel.name) ? 'checked' : ''}>${escapeHtml(channel.name)}</label>`).join('')
  const templates = state.templates.map(template => `<label class="choice"><input type="checkbox" name="template_name" value="${escapeHtml(template.name)}" ${(original.bind_template || []).includes(template.name) ? 'checked' : ''}>${escapeHtml(template.name)}</label>`).join('')
  openModal({
    eyebrow: route ? '编辑通知路由' : '新增通知路由', title: route ? original.route_name : '创建通知路由', wide: true,
    body: `<div class="field-row">${formField('route_name', '路由名称', 'text', original.route_name, '例如：VoHive 短信')}${formField('route_id', '路由 ID', 'text', original.route_id, 'route_xxxx', '推送接口使用的唯一 ID，修改后旧地址立即失效')}</div>${formField('push_img', '默认通知图片', 'url', original.push_img || '', 'https://...', '发送方未提供图片时使用此地址')}${formField('active', '启用路由', 'checkbox', original.active !== false, '', '关闭后该路由将拒绝新的推送请求')}<div class="form-section"><h3 class="form-section-title">发送渠道</h3><div class="multi-select">${channels || '请先创建通知渠道'}</div></div><div class="form-section"><h3 class="form-section-title">绑定模板</h3><div class="multi-select">${templates || '暂无模板；不绑定时直接透传标题和内容'}</div><p class="preview-note">PVE、Emby 和 Watchtower 事件会根据事件类型选择绑定模板，普通推送可不绑定。</p></div>`,
    onSubmit: async form => {
      const data = new FormData(form)
      const routeName = String(data.get('route_name') || '').trim()
      const routeId = String(data.get('route_id') || '').trim()
      const channelNames = data.getAll('channel_name').map(String)
      if (!routeName || !routeId) throw new Error('路由名称和 ID 不能为空')
      if (!channelNames.length) throw new Error('至少选择一个发送渠道')
      if ((state.config.routes || []).some(item => item.route_id === routeId && item.route_id !== route?.route_id)) throw new Error('路由 ID 已存在')
      const next = { ...original, route_name: routeName, route_id: routeId, channel_name: channelNames, bind_template: data.getAll('template_name').map(String), push_img: String(data.get('push_img') || '').trim(), active: data.has('active') }
      const routes = [...(state.config.routes || [])]
      const index = routes.findIndex(item => item.route_id === route?.route_id)
      if (index >= 0) routes[index] = next
      else routes.push(next)
      await saveConfig({ ...state.config, routes }, route ? '路由已更新' : '路由已创建')
    },
  })
}

export const routeActions = {
  'add-route': () => openRouteForm(),
  'edit-route': target => openRouteForm((state.config.routes || []).find(item => item.route_id === target.dataset.id)),
  'delete-route': target => {
    const route = state.config.routes.find(item => item.route_id === target.dataset.id)
    const base = (state.config.app?.site_url || location.origin).replace(/\/$/, '')
    const endpoint = `${base}/api/service/notify/${encodeURIComponent(route.route_id)}/{title}/{content}`
    return confirmModal('删除通知路由', `确定删除“${route.route_name}”吗？现有调用地址将立即失效。\n\n调用地址：${endpoint}`, async () => saveConfig({ ...state.config, routes: state.config.routes.filter(item => item.route_id !== route.route_id) }, '路由已删除'), true)
  },
  'copy-route': async target => {
    const base = (state.config.app?.site_url || location.origin).replace(/\/$/, '')
    await copyText(`${base}/api/service/notify?route_id=${encodeURIComponent(target.dataset.id)}&title={title}&content={content}`)
    return toast('调用地址已复制')
  },
}

export default {
  render: renderRoutes,
  actions: routeActions,
}
