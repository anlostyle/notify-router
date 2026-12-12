let unauthorizedHandler = null

/** 注册 401 未认证回调（由入口层接入 showLogin，避免 api 与 navigation 形成循环依赖）。 */
export function setUnauthorizedHandler(handler) {
  unauthorizedHandler = typeof handler === 'function' ? handler : null
}

export async function api(path, options = {}) {
  const hasJsonBody = options.body && !(options.body instanceof FormData)
  const response = await fetch(path, {
    ...options,
    headers: { ...(hasJsonBody ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) },
  })
  const text = await response.text()
  let data = null
  try { data = text ? JSON.parse(text) : null } catch { data = text }
  if (!response.ok) {
    if (response.status === 401 && path !== '/api/admin/login') unauthorizedHandler?.()
    throw new Error(data?.detail || data?.message || text || `HTTP ${response.status}`)
  }
  return data
}

export async function copyText(value) {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(value)
  const field = document.createElement('textarea')
  field.value = value
  field.style.position = 'fixed'
  field.style.opacity = '0'
  document.body.append(field)
  field.select()
  const copied = document.execCommand('copy')
  field.remove()
  if (!copied) throw new Error('当前浏览器不支持自动复制，请手动复制接口地址')
}
