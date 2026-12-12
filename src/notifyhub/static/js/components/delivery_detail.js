import { icon, escapeHtml, formatDate, statusText } from '../core/dom.js'
import { api } from '../core/api.js'
import { openModal, closeModal } from './modal.js'
import { toast } from './toast.js'

let deliveryUpdatedHandler = null

/** 注册投递重试完成后的页面刷新回调，避免组件层反向依赖 navigation.js。 */
export function setDeliveryUpdatedHandler(handler) {
  deliveryUpdatedHandler = typeof handler === 'function' ? handler : null
}

export function openDeliveryDetail(item, { onRetry } = {}) {
  if (!item) return
  const failed = item.status === 'failed'
  const nextAttempt = item.status === 'retry' && item.next_attempt_at ? new Date(Number(item.next_attempt_at) * 1000).toLocaleString('zh-CN', { hour12: false }) : ''
  openModal({
    eyebrow: `投递 #${item.id}`, title: item.title || '无标题通知', wide: true,
    noSubmit: !failed, submitText: '重新发送',
    onSubmit: failed ? async () => {
      await api(`/api/admin/deliveries/${item.id}/retry`, { method: 'POST' })
      closeModal()
      toast('已重新加入发送队列')
      if (onRetry) await onRetry()
      else await deliveryUpdatedHandler?.()
    } : null,
    body: `<div class="detail-grid"><div class="info-row"><span>状态</span><span class="status-badge ${escapeHtml(item.status)}">${escapeHtml(statusText(item.status))}</span></div><div class="info-row"><span>尝试次数</span><strong>${escapeHtml(item.attempts || 0)}</strong></div><div class="info-row"><span>创建时间</span><strong>${escapeHtml(formatDate(item.outbox_created_at || item.created_at))}</strong></div><div class="info-row"><span>${nextAttempt ? '下次重试' : '更新时间'}</span><strong>${escapeHtml(nextAttempt || formatDate(item.updated_at))}</strong></div></div>${item.last_error ? `<div class="form-section"><h3 class="form-section-title">失败原因</h3><pre class="error-block">${escapeHtml(item.last_error)}</pre></div>` : ''}<div class="form-section"><h3 class="form-section-title">投递链路</h3><p class="route-line"><strong>${escapeHtml(item.route_name)}</strong> <code class="mono">${escapeHtml(item.route_id)}</code> ${icon('chevron')} <strong>${escapeHtml(item.channel_name)}</strong></p></div><div class="form-section"><h3 class="form-section-title">消息内容</h3><div class="message-preview large"><strong>${escapeHtml(item.title || '无标题')}</strong><p>${escapeHtml(item.content || '')}</p></div></div>${item.push_img_url || item.push_link_url ? `<div class="form-section"><h3 class="form-section-title">附加内容</h3><div class="kv">${item.push_img_url ? `<div class="kv-row"><dt>图片</dt><dd class="wrap">${escapeHtml(item.push_img_url)}</dd></div>` : ''}${item.push_link_url ? `<div class="kv-row"><dt>链接</dt><dd class="wrap">${escapeHtml(item.push_link_url)}</dd></div>` : ''}</div></div>` : ''}`,
  })
}
