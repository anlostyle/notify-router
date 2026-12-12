import { $, $$ } from './dom.js'
import { PALETTES } from './constants.js'
import { state } from './state.js'
import { api } from './api.js'
import { toast } from '../components/toast.js'

let appearanceUpdatedHandler = null

/** 注册外观更新后的刷新回调，避免 appearance.js 反向依赖 navigation.js。 */
export function setAppearanceUpdatedHandler(handler) {
  appearanceUpdatedHandler = typeof handler === 'function' ? handler : null
}

export function setTheme(theme) {
  document.documentElement.dataset.theme = theme
  localStorage.setItem('notify-theme', theme)
  const icon = theme === 'dark' ? '#i-sun' : '#i-moon'
  const label = theme === 'dark' ? '切换到浅色主题' : '切换到深色主题'
  $('#theme-icon')?.setAttribute('href', icon)
  $('#login-theme-icon')?.setAttribute('href', icon)
  $$('.theme-button').forEach(button => { button.setAttribute('aria-label', label); button.title = label })
  $('#theme-color')?.setAttribute('content', theme === 'dark' ? '#0b0d12' : '#f4f5f8')
}

export function setPalette(index) {
  index = PALETTES[index] ? index : 7
  const item = PALETTES[index]
  document.documentElement.style.setProperty('--primary', item[1])
  document.documentElement.style.setProperty('--primary-strong', item[2])
  document.documentElement.style.setProperty('--primary-soft', `${item[1]}26`)
  document.documentElement.style.setProperty('--primary-grad', `linear-gradient(180deg, ${item[1]}, ${item[2]})`)
  document.documentElement.style.setProperty('--nav-active-bg', `${item[1]}26`)
  document.documentElement.style.setProperty('--nav-active-text', item[1])
  document.documentElement.style.setProperty('--nav-badge-bg', `${item[1]}20`)
  document.documentElement.style.setProperty('--nav-badge-text', item[1])
  document.querySelectorAll('.brand-mark, #user-avatar').forEach(node => { node.style.background = `linear-gradient(145deg, ${item[1]}, ${item[2]})` })
  localStorage.setItem('notify-palette', String(index))
}

export function applyAppearance(appearance = state.appearance, cache = true) {
  const root = document.documentElement
  const number = (key, fallback) => Math.max(0, Math.min(100, Number(appearance?.[key] ?? fallback)))
  const opacity = number('appearance_glass_opacity', 50)
  const brightness = number('appearance_glass_brightness', 45)
  const blur = number('appearance_glass_blur', 10)
  const mask = number('appearance_mask_opacity', 50)
  const uploaded = /^\/api\/appearance\/background\/[0-9a-f]{64}\.(?:png|jpg|webp|gif|avif)$/.test(appearance?.appearance_background || '') ? appearance.appearance_background : ''
  let remote = ''
  try {
    const url = new URL(String(appearance?.appearance_background_url || ''))
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) {
      url.searchParams.set('_notify_refresh', String(Math.floor(performance.timeOrigin)))
      remote = url.href
    }
  } catch { /* invalid URLs are rejected by the server */ }
  const background = remote || uploaded
  root.style.setProperty('--glass-opacity', `${100 - opacity}%`)
  root.style.setProperty('--glass-brightness', (0.65 + brightness / 100 * .7).toFixed(2))
  root.style.setProperty('--glass-dim', Math.max(0, (50 - brightness) / 50 * .28).toFixed(3))
  root.style.setProperty('--glass-light', Math.max(0, (brightness - 50) / 50 * .2).toFixed(3))
  root.style.setProperty('--glass-blur', `${blur}px`)
  root.style.setProperty('--page-dim', Math.max(0, (50 - mask) / 50 * .72).toFixed(3))
  root.style.setProperty('--page-light', Math.max(0, (mask - 50) / 50 * .28).toFixed(3))
  root.style.setProperty('--instance-background', background ? `url("${background}")` : 'none')
  root.dataset.hasBackground = background ? 'true' : 'false'
  if (cache) {
    localStorage.setItem('notify-appearance', JSON.stringify({
      appearance_background: uploaded,
      appearance_background_url: appearance?.appearance_background_url || '',
      appearance_glass_opacity: opacity,
      appearance_glass_brightness: brightness,
      appearance_glass_blur: blur,
      appearance_mask_opacity: mask,
    }))
  }
}

export function togglePaletteMenu(button) {
  const existing = $('#palette-menu')
  if (existing) { button.setAttribute('aria-expanded', 'false'); return existing.remove() }
  const selected = Number(localStorage.getItem('notify-palette') || 7)
  const menu = document.createElement('div')
  menu.id = 'palette-menu'
  menu.className = 'palette-menu'
  menu.setAttribute('role', 'menu')
  menu.setAttribute('aria-label', '界面配色')
  menu.innerHTML = PALETTES.map((item, index) => `<button class="palette-item ${index === selected ? 'active' : ''}" data-palette="${index}" role="menuitemradio" aria-checked="${index === selected}"><i class="palette-dot" style="background:${item[1]}"></i>${item[0]}</button>`).join('')
  document.body.append(menu)
  button.setAttribute('aria-expanded', 'true')
  const rect = button.getBoundingClientRect()
  menu.style.top = `${Math.min(rect.bottom + 8, window.innerHeight - menu.offsetHeight - 12)}px`
  menu.style.right = `${Math.max(12, window.innerWidth - rect.right)}px`
}

export function appearanceFromControls() {
  const value = (id, fallback) => Math.max(0, Math.min(100, Number($(`#${id}`)?.value ?? fallback)))
  return {
    ...state.appearance,
    appearance_glass_opacity: value('glass-opacity', 50),
    appearance_glass_brightness: value('glass-brightness', 45),
    appearance_glass_blur: value('glass-blur', 10),
    appearance_mask_opacity: value('mask-opacity', 50),
  }
}

export async function saveAppearance(payload, message) {
  state.appearance = await api('/api/admin/appearance', { method: 'PUT', body: JSON.stringify(payload) })
  applyAppearance(state.appearance)
  appearanceUpdatedHandler?.()
  toast(message)
}

export function uploadAppearanceBackground() {
  const input = Object.assign(document.createElement('input'), { type: 'file', accept: 'image/png,image/jpeg,image/webp,image/gif,image/avif' })
  input.onchange = async () => {
    const file = input.files?.[0]
    if (!file) return
    if (file.size > 5 * 1024 * 1024) return toast('上传失败', '背景图不能超过 5 MB', 'error')
    const body = new FormData()
    body.append('background', file)
    try {
      state.appearance = await api('/api/admin/appearance/backgrounds', { method: 'POST', body })
      applyAppearance(state.appearance)
      appearanceUpdatedHandler?.()
      toast('背景图已保存')
    } catch (error) {
      toast('上传失败', error.message, 'error')
    }
  }
  input.click()
}
