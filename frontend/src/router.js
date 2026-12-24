import { createRouter, createWebHistory } from 'vue-router'
import http, { auth, checkSetup, setupState } from './api.js'
import { loadSites, pickSite, siteState } from './site.js'

const routes = [
  { path: '/setup', name: 'setup', component: () => import('./views/Setup.vue'), meta: { public: true } },
  { path: '/login', name: 'login', component: () => import('./views/Login.vue'), meta: { public: true } },
  { path: '/', name: 'overview', component: () => import('./views/Overview.vue') },
  { path: '/hosts', name: 'hosts', component: () => import('./views/Hosts.vue') },
  { path: '/hosts/:hostKey', name: 'host', component: () => import('./views/HostDetail.vue'), props: true },
  { path: '/apps', name: 'apps', component: () => import('./views/Apps.vue') },
  { path: '/apps/:id', name: 'app', component: () => import('./views/AppDetail.vue'), props: true },
  { path: '/flow', name: 'flow', component: () => import('./views/Flow.vue') },
  { path: '/people', name: 'people', component: () => import('./views/People.vue') },
  { path: '/people/:id', name: 'person', component: () => import('./views/PersonDetail.vue'), props: true },
  { path: '/audit', name: 'audit', component: () => import('./views/Audit.vue') },
  { path: '/rules', name: 'rules', component: () => import('./views/Rules.vue') },
  { path: '/settings', name: 'settings', component: () => import('./views/Settings.vue') },
  { path: '/sites', name: 'sites', component: () => import('./views/Sites.vue') },
  { path: '/:pathMatch(.*)*', redirect: '/' },
]

const router = createRouter({ history: createWebHistory(), routes })

let sitesTask = null
router.beforeEach(async to => {
  if (!setupState.checked) {
    // 首次打开：页面代码和站点列表不等安装状态，一起取，少排几次队
    for (const r of to.matched) if (typeof r.components?.default === 'function') r.components.default().catch(() => {})
    if (!to.meta.public && auth.token) { sitesTask = loadSites(http); sitesTask.catch(() => {}) }
    try { await checkSetup() } catch (e) { /* 后端不可达时照常进入页面，由页面显示错误 */ }
  }
  if (!setupState.configured && to.name !== 'setup') return { name: 'setup' }
  if (setupState.configured && to.name === 'setup') return { name: 'login' }
  if (!to.meta.public && !auth.token) return { name: 'login', query: { next: to.fullPath } }
  if (to.meta.public) return
  // 多站点（0.7.0）：地址里保持 ?site=，换页时带上；“全部”是单独的总览页 /sites
  if (!siteState.loaded) {
    const task = sitesTask || loadSites(http)
    sitesTask = null
    try { await task } catch (e) { /* 拿不到站点列表时按单站点显示 */ }
  }
  if (!siteState.multi) {
    if (to.name === 'sites') return { path: '/' }
    if (to.query.site) { const q = { ...to.query }; delete q.site; return { path: to.path, query: q, hash: to.hash, replace: true } }
    return
  }
  if (to.query.site === 'all') return { name: 'sites' }
  if (to.name === 'sites') return
  const slug = pickSite(to.query.site)
  if (slug && to.query.site !== slug) return { path: to.path, query: { ...to.query, site: slug }, hash: to.hash, replace: true }
})

// 首个页面显示出来、浏览器空闲后，把其它页面的代码先取好，点菜单时不用再等下载
const stop = router.afterEach(to => {
  if (to.meta.public) return
  stop()
  const idle = window.requestIdleCallback || (f => setTimeout(f, 1500))
  setTimeout(() => idle(async () => {
    for (const r of routes) if (r.component && !r.meta?.public) await r.component().catch(() => {})
  }), 1500)
})

export default router
