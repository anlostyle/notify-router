import { $, icon, escapeHtml } from '../core/dom.js'
import { state } from '../core/state.js'
import { api } from '../core/api.js'
import { applyAppearance, appearanceFromControls, saveAppearance, uploadAppearanceBackground } from '../core/appearance.js'
import { renderCurrent, saveConfig, showLogin } from '../core/navigation.js'
import { toast } from '../components/toast.js'
import { openModal, closeModal, confirmModal } from '../components/modal.js'
import { formField, passwordField, maskSecret } from '../components/forms.js'

export function renderSettings() {
  const app = state.config.app || {}
  const appearance = state.appearance || {}
  const backgrounds = appearance.appearance_backgrounds || []
  const randomBackgroundUrl = appearance.appearance_background_url || ''
  const gallery = backgrounds.length ? backgrounds.map((background, index) => {
    const filename = background.split('/').pop()
    const active = !randomBackgroundUrl && background === appearance.appearance_background
    return `<div class="appearance-thumb ${active ? 'active' : ''}" data-action="select-background" data-background="${escapeHtml(background)}" role="button" tabindex="0" aria-label="使用背景图 ${index + 1}" aria-pressed="${active}" style="background-image:url('${escapeHtml(background)}')"><button class="appearance-delete" data-action="delete-background" data-filename="${escapeHtml(filename)}" type="button" title="删除背景图" aria-label="删除背景图 ${index + 1}">${icon('trash')}</button></div>`
  }).join('') : '<div class="appearance-empty">尚未上传背景图</div>'
  const slider = (key, label, value) => `<label class="appearance-slider"><span>${label}</span><output id="${key}-value">${escapeHtml(value)}%</output><input id="${key}" data-appearance-setting type="range" min="0" max="100" value="${escapeHtml(value)}"></label>`
  return `<div class="settings-grid">
    <section class="panel"><header class="panel-header"><div><h2>站点设置</h2><p>管理后台的基础信息</p></div><button class="button secondary small" data-action="edit-settings">${icon('edit')}编辑</button></header><div class="panel-body settings-list"><div class="info-row"><span>应用名称</span><strong>${escapeHtml(app.app_name || 'Notify')}</strong></div><div class="info-row"><span>站点地址</span><strong>${escapeHtml(app.site_url || location.origin)}</strong></div><div class="info-row"><span>记录保留</span><strong>${escapeHtml(app.record_retention_days || 90)} 天</strong></div><div class="info-row"><span>GitHub Token</span><span class="${app.github_token ? 'tag purple' : 'tag'}">${escapeHtml(maskSecret(app.github_token))}</span></div></div></section>
    <section class="panel"><header class="panel-header"><div><h2>管理员安全</h2><p>修改管理后台登录密码</p></div><button class="button secondary small" data-action="change-password">${icon('settings')}修改密码</button></header><div class="panel-body settings-list"><div class="info-row"><span>当前账户</span><strong>${escapeHtml(state.session?.username || 'admin')}</strong></div><div class="info-row"><span>密码状态</span><span class="status-badge ${state.status.password_change_required ? 'pending' : 'active'}">${state.status.password_change_required ? '需要修改' : '已设置'}</span></div><p class="form-note">密码会保存到数据目录，修改后立即生效，并使其他登录会话失效。</p></div></section>
    <section class="panel settings-wide appearance-settings"><header class="panel-header"><div><h2>外观</h2><p>首页背景与界面质感</p></div></header><div class="panel-body"><div class="appearance-remote"><div><h3>随机图接口</h3><p>每次刷新页面重新请求一张背景图，不会下载到 Notify 容器。</p></div><div class="appearance-remote-control"><label class="field"><span>图片接口 URL</span><input id="random-background-url" type="url" value="${escapeHtml(randomBackgroundUrl)}" placeholder="https://t.alcy.cc/pc" autocomplete="off"><small>仅支持无账号密码的 HTTP 或 HTTPS 地址</small></label><button class="button primary" data-action="save-random-background" type="button">${randomBackgroundUrl ? '更新接口' : '启用随机图'}</button></div></div><div class="appearance-divider"><span>或使用已上传图片</span></div><h3>本地背景图库</h3><p class="form-note">建议使用 16:9 的高分辨率横图。图片保存在服务端图库中，最多保留 20 张；点选即可切换，同一实例的其他设备也会使用该设置。</p><div class="appearance-gallery">${gallery}</div><div class="appearance-actions"><button class="button secondary" data-action="upload-background" type="button">${icon('upload')}上传背景图</button><button class="button danger" data-action="clear-background" type="button">使用默认背景</button></div></div></section>
    <section class="panel settings-wide appearance-texture"><header class="panel-header"><div><h2>界面质感</h2><p>调整液态玻璃卡片的透明度、明暗与模糊效果</p></div></header><div class="panel-body">${slider('glass-opacity', '玻璃透明度', appearance.appearance_glass_opacity ?? 50)}${slider('glass-brightness', '玻璃明暗', appearance.appearance_glass_brightness ?? 45)}${slider('glass-blur', '玻璃折射与模糊', appearance.appearance_glass_blur ?? 10)}${slider('mask-opacity', '页面明暗', appearance.appearance_mask_opacity ?? 50)}<div class="appearance-footer"><span class="form-note">保存后跨设备生效</span><button class="button danger" data-action="reset-appearance" type="button">恢复默认</button><button class="button primary" data-action="save-appearance" type="button">保存</button></div></div></section>
    <section class="panel settings-wide"><header class="panel-header"><div><h2>运行信息</h2><p>当前实例状态</p></div><span class="status-badge ${state.health?.status === 'ok' ? 'active' : 'failed'}">${state.health?.status === 'ok' ? '正常' : '异常'}</span></header><div class="panel-body settings-list"><div class="info-row"><span>系统版本</span><code class="code">v${escapeHtml(state.status.version)}</code></div><div class="info-row"><span>通知渠道</span><strong>${state.status.channels}</strong></div><div class="info-row"><span>通知路由</span><strong>${state.status.routes}</strong></div><div class="info-row"><span>投递线程</span><span class="status-badge ${state.health?.worker?.healthy ? 'active' : 'failed'}">${state.health?.worker?.healthy ? `运行中 · ${escapeHtml(state.health.worker.heartbeat_age)}s 前心跳` : '未响应'}</span></div><div class="info-row"><span>插件任务</span><span class="status-badge ${state.status.plugin_tasks ? 'active' : 'inactive'}">${state.status.plugin_tasks ? '运行中' : '已暂停'}</span></div><div class="info-row"><span>API 文档</span><a class="code" href="/docs" target="_blank" rel="noopener">/docs</a></div></div></section>
  </div>`
}

export function openPasswordForm(required = false) {
  openModal({
    eyebrow: '管理员安全',
    title: required ? '请先修改默认密码' : '修改管理员密码',
    submitText: '更新密码',
    body: `${required ? '<div class="form-note">当前使用的是默认密码。为保护你的通知配置，请先设置一个新的管理员密码。</div>' : ''}${passwordField('current_password', '当前密码', 'current-password')}${passwordField('new_password', '新密码', 'new-password')}${passwordField('confirm_password', '确认新密码', 'new-password')}<p class="form-note">新密码至少需要 8 个字符。更新后当前及其他登录会话都会失效。</p>`,
    onSubmit: async form => {
      const data = new FormData(form)
      const currentPassword = String(data.get('current_password') || '')
      const newPassword = String(data.get('new_password') || '')
      const confirmPassword = String(data.get('confirm_password') || '')
      if (!currentPassword || !newPassword || !confirmPassword) throw new Error('请完整填写密码')
      if (newPassword !== confirmPassword) throw new Error('两次输入的新密码不一致')
      await api('/api/admin/password', { method: 'POST', body: JSON.stringify({ current_password: currentPassword, new_password: newPassword, confirm_password: confirmPassword }) })
      closeModal()
      await api('/api/admin/logout', { method: 'POST' })
      $('#login-error').textContent = '密码已更新，请使用新密码登录'
      showLogin()
    },
  })
}

function openSettingsForm() {
  const app = state.config.app || {}
  openModal({
    eyebrow: '系统管理', title: '编辑站点设置',
    body: `${formField('app_name', '应用名称', 'text', app.app_name || 'Notify')}${formField('site_url', '站点公网地址', 'url', app.site_url || '', 'https://notify.example.com', '用于生成对外接口地址')}${formField('record_retention_days', '记录保留天数', 'number', app.record_retention_days || 90)}${formField('github_token', 'GitHub Token', 'password', app.github_token || '', '', '以明文保存和显示')}`,
    onSubmit: async form => {
      const data = new FormData(form)
      const githubToken = String(data.get('github_token') || '').trim()
      const nextApp = {
        ...app,
        app_name: String(data.get('app_name') || '').trim() || 'Notify',
        site_url: String(data.get('site_url') || '').trim(),
        record_retention_days: Math.max(1, Number(data.get('record_retention_days') || 90)),
        github_token: githubToken,
      }
      await saveConfig({ ...state.config, app: nextApp }, '系统设置已更新')
    },
  })
}

export const settingsActions = {
  'change-password': () => openPasswordForm(),
  'edit-settings': () => openSettingsForm(),
  'upload-background': () => uploadAppearanceBackground(),
  'save-random-background': () => {
    const url = String($('#random-background-url')?.value || '').trim()
    return saveAppearance({ ...state.appearance, appearance_background_url: url }, url ? '随机背景已启用' : '随机背景已关闭')
  },
  'select-background': target => saveAppearance({ ...state.appearance, appearance_background: target.dataset.background || '', appearance_background_url: '' }, '背景图已切换'),
  'clear-background': () => saveAppearance({ ...state.appearance, appearance_background: '', appearance_background_url: '' }, '已使用默认背景'),
  'save-appearance': () => saveAppearance(appearanceFromControls(), '界面质感已保存'),
  'reset-appearance': () => {
    const defaults = { 'glass-opacity': 50, 'glass-brightness': 45, 'glass-blur': 10, 'mask-opacity': 50 }
    Object.entries(defaults).forEach(([id, value]) => {
      const control = $(`#${id}`)
      const output = $(`#${id}-value`)
      if (control) control.value = value
      if (output) output.textContent = `${value}%`
    })
    applyAppearance(appearanceFromControls(), false)
  },
  'delete-background': target => confirmModal('删除背景图', '确定删除这张背景图吗？删除后无法恢复。', async () => {
    state.appearance = await api(`/api/admin/appearance/backgrounds/${encodeURIComponent(target.dataset.filename)}`, { method: 'DELETE' })
    applyAppearance(state.appearance)
    closeModal()
    renderCurrent()
    toast('背景图已删除')
  }, true),
  'export-config': async () => {
    const data = await api('/api/admin/export')
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const link = document.createElement('a')
    link.href = URL.createObjectURL(blob)
    link.download = 'notify-router-config.json'
    link.click()
    URL.revokeObjectURL(link.href)
    return toast('配置已导出')
  },
  'import-config': () => {
    const input = Object.assign(document.createElement('input'), { type: 'file', accept: '.json,application/json' })
    input.onchange = async () => {
      try {
        const data = JSON.parse(await input.files[0].text())
        await api('/api/admin/import', { method: 'PUT', body: JSON.stringify(data) })
        toast('配置已导入，请刷新页面')
      } catch (error) {
        toast('配置导入失败', error.message, 'error')
      }
    }
    input.click()
  },
}

export default {
  render: renderSettings,
  actions: settingsActions,
  openPasswordForm,
}
