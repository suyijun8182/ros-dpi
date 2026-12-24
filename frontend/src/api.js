import axios from 'axios'
import { computed, reactive } from 'vue'
import router from './router.js'
import { resetSites, siteState } from './site.js'

export const auth = reactive({ token: read('rosdpi.token'), username: read('rosdpi.user'), role: read('rosdpi.role') })
// 普通用户（role=user）只读；没有角色信息时按管理员显示，真正的权限由后端判断
export const isAdmin = computed(() => auth.role !== 'user')

function read(k) {
  try { return localStorage.getItem(k) || '' } catch (e) { return '' }
}

export function setAuth(token, username, role) {
  forgetSnaps()
  if (!token || username !== auth.username) resetSites()
  auth.token = token || ''
  auth.username = username || ''
  auth.role = role || ''
  try {
    if (token) { localStorage.setItem('rosdpi.token', token); localStorage.setItem('rosdpi.user', username); localStorage.setItem('rosdpi.role', role || '') }
    else { ['rosdpi.token', 'rosdpi.user', 'rosdpi.role'].forEach(k => localStorage.removeItem(k)) }
  } catch (e) { /* ignore */ }
}

const http = axios.create({ baseURL: '/api', timeout: 20000 })

// 不按站点的接口：登录 / 账号、安装向导、站点列表本身
const GLOBAL_API = /^\/(auth|setup|sites|health)(\/|$)/

http.interceptors.request.use(cfg => {
  if (auth.token) cfg.headers.Authorization = `Bearer ${auth.token}`
  // 多站点：自动带上当前站点（调用方显式给了 site 时不覆盖）
  if (siteState.multi && siteState.current && !GLOBAL_API.test(cfg.url || '')) {
    cfg.params = { site: siteState.current, ...(cfg.params || {}) }
  }
  return cfg
})

http.interceptors.response.use(r => {
  if (r.config.method !== 'get') forgetSnaps()
  return r.data
}, err => {
  if (err.response?.status === 503 && !err.config.url.startsWith('/setup/')) {
    setupState.configured = false
    router.push({ name: 'setup' })
  } else if (err.response?.status === 401 && !err.config.url.startsWith('/auth/') &&
             err.config.headers.Authorization === `Bearer ${auth.token}`) {
    setAuth('')
    router.push({ name: 'login', query: { next: router.currentRoute.value.fullPath } })
  }
  const d = err.response?.data?.detail
  // 参数校验失败（422）时 detail 是数组，拼成一句话
  err.message = (Array.isArray(d) ? d.map(x => `${x.loc?.[x.loc.length - 1] ?? ''}: ${x.msg}`).join('; ') : d) || err.message
  return Promise.reject(err)
})

// 看过的数据先直接显示、同时在后台取新的：换页、来回切换时间范围时不用对着空白页等。
// 只放在内存里（刷新页面就没了）；改过任何东西就全部作废，免得闪出旧内容
const snaps = new Map()
const SNAP_MS = 10 * 60 * 1000
const SNAP_MAX = 40
let snapGen = 0
export function forgetSnaps() {
  snapGen++
  snaps.clear()
}

/** apply(数据) 可能调用两次：先是上次的数据（有的话），再是新取到的 */
export async function getFresh(url, params, apply) {
  const key = JSON.stringify([auth.username, siteState.current, url, params])
  const old = snaps.get(key)
  if (old && Date.now() - old.at < SNAP_MS) apply(old.data)
  const gen = snapGen
  const data = await http.get(url, { params })
  if (gen === snapGen) {
    snaps.delete(key)
    snaps.set(key, { data, at: Date.now() })
    if (snaps.size > SNAP_MAX) snaps.delete(snaps.keys().next().value)
  }
  apply(data)
}

// 安装向导状态：数据库是否已配置（未配置时所有页面都先进入 /setup）
export const setupState = reactive({ checked: false, configured: true, present: true })

export async function checkSetup() {
  const r = await http.get('/setup/status')
  Object.assign(setupState, { checked: true, configured: r.configured, present: r.config_present })
  return setupState
}

export const enc = s => encodeURIComponent(s)
export default http
