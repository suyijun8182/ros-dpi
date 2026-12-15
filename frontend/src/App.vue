<template>
  <router-view v-if="$route.meta.public" />
  <div v-else class="shell" :class="{ mini: ui.side === 'mini', drawer }">
    <!-- 顶栏：logo 区与侧边栏同宽，然后是折叠按钮、面包屑、搜索、工具按钮 -->
    <header class="top">
      <router-link to="/" class="brand" :aria-label="dashboardTitle || 'ROS-DPI'"><Logo :title="dashboardTitle" /></router-link>
      <button class="btn ghost icon" @click="toggleSide" :aria-label="t('shell.toggleMenu')" :title="t('shell.toggleMenu')"><Icon name="menu" /></button>
      <nav class="crumb" aria-label="breadcrumb">
        <span class="faint brand-crumb" :title="dashboardTitle || 'ROS-DPI'">{{ dashboardTitle || 'ROS-DPI' }}</span>
        <template v-for="c in crumbs" :key="c.label"><Icon name="chevron" :size="14" class="faint" />
          <router-link v-if="c.to" :to="c.to">{{ c.label }}</router-link><b v-else>{{ c.label }}</b></template>
      </nav>
      <span class="sp" />
      <!-- 多站点（0.7.0）：只有站点 ≥2 个时出现；离线的站点标出来 -->
      <label v-if="siteState.multi" class="site-pick" :title="t('sites.switch')">
        <Icon name="flow" :size="16" class="faint" />
        <select :value="route.name === 'sites' ? 'all' : siteState.current" @change="switchSite($event.target.value)"
                :aria-label="t('sites.switch')">
          <option value="all">{{ t('sites.all') }}</option>
          <option v-for="s in siteState.list" :key="s.slug" :value="s.slug">{{ s.name }}{{ siteDown(s) ? ' · ' + t('sites.offline') : '' }}</option>
        </select>
      </label>
      <SearchBox class="search" :pages="pages" />
      <div class="tools">
        <button class="btn ghost icon" @click="toggleTheme" :aria-label="t('common.theme')" :title="t('common.theme')"><Icon :name="ui.theme === 'dark' ? 'sun' : 'moon'" /></button>
        <button class="btn ghost icon" @click="setLang(locale === 'zh' ? 'en' : 'zh')" :title="t('common.lang')" :aria-label="t('common.lang')"><Icon name="lang" /></button>
        <span class="user">{{ auth.username || 'admin' }}<span v-if="auth.role === 'user'" class="pill grey role">{{ t('users.roles.user') }}</span></span>
        <button class="btn ghost icon" @click="logout" :aria-label="t('nav.logout')" :title="t('nav.logout')"><Icon name="logout" /></button>
      </div>
    </header>

    <div class="scrim" v-if="drawer" @click="drawer = false" />
    <aside class="side" :aria-label="t('shell.menu')">
      <nav class="nav">
        <router-link v-for="n in nav" :key="n.to" :to="n.to" :class="{ on: isOn(n) }" :title="ui.side === 'mini' ? navLabel(n) : null" @click="drawer = false">
          <Icon :name="n.icon" :size="19" /><span>{{ navLabel(n) }}</span>
        </router-link>
      </nav>
      <div class="side-foot"><span class="dot" :class="status" /><span>v{{ version }}</span>
        <router-link v-if="auth.role !== 'user'" to="/settings?tab=system" class="pill grey scene" :title="t('people.sceneGo')">{{ L('badge') }}</router-link>
        <span v-else class="pill grey scene">{{ L('badge') }}</span></div>
    </aside>

    <main class="main">
      <!-- 换站点时整页重新挂载、重新取数 -->
      <div class="page"><router-view :key="[auth.username, siteState.current].join('/')" /></div>
      <footer class="foot">ROS-DPI v{{ version }} · {{ t('app.subtitle') }} ·
        <a href="https://github.com/suyijun8182/ros-dpi" target="_blank" rel="noopener">GitHub</a></footer>
    </main>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import http, { auth, setAuth } from './api.js'
import Icon from './components/Icon.vue'
import Logo from './components/Logo.vue'
import SearchBox from './components/SearchBox.vue'
import { setLang } from './i18n/index.js'
import { toggleTheme, ui } from './state.js'
import { L, loadScene, sceneScope } from './scenario.js'
import { siteState } from './site.js'
import { dashboardTitle } from './branding.js'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()
const drawer = ref(false)
const version = ref('')
const status = ref('')

const nav = [
  { to: '/', label: 'nav.overview', icon: 'overview' },
  { to: '/hosts', label: 'nav.hosts', icon: 'hosts' },
  { to: '/apps', label: 'nav.apps', icon: 'apps' },
  { to: '/flow', label: 'nav.flow', icon: 'flow' },
  { to: '/people', label: 'nav.people', icon: 'people' },
  { to: '/audit', label: 'nav.audit', icon: 'audit' },
  { to: '/rules', label: 'nav.rules', icon: 'rules' },
  { to: '/settings', label: 'nav.settings', icon: 'settings' },
]
// 人员页的称呼跟场景走（家庭成员 / 人员）
const navLabel = n => (n.to === '/people' ? L('nav') : t(n.label))
const pages = computed(() => nav.map(n => ({ to: n.to, label: navLabel(n) })))
const isOn = n => (n.to === '/' ? route.path === '/' : route.path.startsWith(n.to))

// 面包屑：一级页面 + 详情页
const crumbs = computed(() => {
  const top = nav.find(isOn)
  if (!top) return []
  const out = [{ label: navLabel(top), to: route.path === top.to ? null : top.to }]
  if (route.name === 'host') out.push({ label: t('shell.hostDetail') })
  if (route.name === 'app') out.push({ label: t('shell.appDetail') })
  if (route.name === 'person') out.push({ label: L('person') })
  return out
})

// 窄屏：折叠按钮打开抽屉；宽屏：在完整 / 只有图标之间切换
function toggleSide() {
  if (window.matchMedia('(max-width: 860px)').matches) drawer.value = !drawer.value
  else ui.side = ui.side === 'mini' ? 'full' : 'mini'
}
watch(() => route.fullPath, () => (drawer.value = false))

// 登录后、进入管理页面时再读版本和采集状态（App 在登录页也会挂载，那时还没有令牌）
async function loadInfo(scope) {
  try {
    // 三个请求互不依赖，一起发；单个失败不影响其它（/auth/me 的角色要单独兜住，401 会跳登录）
    const [v, me, sys] = await Promise.allSettled([http.get('/health'), http.get('/auth/me'), http.get('/system')])
    if (scope !== sceneScope.value || !auth.token) return
    if (v.status === 'fulfilled') version.value = v.value.version
    if (me.status === 'fulfilled') {
      auth.role = me.value.role || ''  // 管理员可能改了你的角色
      try { localStorage.setItem('rosdpi.role', auth.role) } catch (e) { /* ignore */ }
    }
    if (sys.status === 'fulfilled') {
      status.value = sys.value.collector.flow_ok ? 'on' : 'warn'
      dashboardTitle.value = sys.value.dashboard_title || ''
    }
  } catch (e) { /* 只影响侧边栏底部的小字 */ }
}
watch([() => !!route.name && !route.meta.public && !!auth.token, sceneScope], ([active, scope]) => {
  version.value = status.value = dashboardTitle.value = ''
  if (active) {
    loadScene()
    loadInfo(scope)
  }
}, { immediate: true })
watch(dashboardTitle, title => { document.title = title || 'ROS-DPI' })

// 站点离线：停用了，或配了 RouterOS 但连不上，或 3 分钟没收到流量
const siteDown = s => !s.enabled || (s.ros_enabled && !s.ros_ok && s.ros_last_poll) || !s.receiving

function switchSite(slug) {
  if (slug === 'all') { router.push({ name: 'sites' }); return }
  // 详情页（某台终端 / 某个人）在别的站点不一定有，回到它的列表页
  const back = { host: '/hosts', app: '/apps', person: '/people' }[route.name]
  const path = back || (route.name === 'sites' ? '/' : route.path)
  const query = back || route.name === 'sites' ? {} : { ...route.query }
  router.push({ path, query: { ...query, site: slug } })
}

function logout() {
  setAuth('')
  router.push('/login')
}
</script>

<style scoped>
.brand-crumb { max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.user .role { margin-left: 6px; height: 20px; font-size: 11px; }
.site-pick { display: flex; align-items: center; gap: 6px; height: 36px; padding: 0 4px 0 10px; border: 1px solid var(--line);
  border-radius: 10px; background: var(--panel); flex: none; }
.site-pick select { border: 0; background: transparent; color: var(--ink); font: 500 13.5px/1 inherit; height: 34px;
  max-width: 180px; cursor: pointer; padding-right: 4px; }
.site-pick select:focus { outline: none; }
.site-pick:focus-within { border-color: var(--brand-ink); }
.shell { min-height: 100vh; }
.top {
  position: sticky; top: 0; z-index: 30; height: var(--top); display: flex; align-items: center; gap: 10px;
  background: var(--panel); border-bottom: 1px solid var(--line); padding: 0 16px 0 0;
}
.brand { width: var(--side); flex: none; display: flex; align-items: center; padding-left: 18px; }
.mini .brand { width: 64px; padding-left: 12px; overflow: hidden; }
.mini .brand :deep(.wm) { display: none; }
.icon { width: 36px; height: 36px; padding: 0; border-radius: 10px; }
.crumb { display: flex; align-items: center; gap: 6px; font-size: 14px; white-space: nowrap; min-width: 0; overflow: hidden; }
.crumb a:hover { color: var(--brand-ink); }
.crumb b { font-weight: 600; }
.sp { flex: 1; }
.tools { display: flex; align-items: center; gap: 2px; flex: none; }
.user { font-size: 13.5px; color: var(--muted); padding: 0 6px 0 8px; border-left: 1px solid var(--line); margin-left: 6px; }

.side {
  position: fixed; top: var(--top); bottom: 0; left: 0; width: var(--side); background: var(--panel);
  display: flex; flex-direction: column; padding: 14px 12px; z-index: 20; border-right: 1px solid var(--line);
}
.mini .side { width: 64px; padding: 14px 8px; }
.nav { display: flex; flex-direction: column; gap: 4px; }
.nav a {
  display: flex; align-items: center; gap: 12px; height: 44px; padding: 0 14px; border-radius: 10px;
  color: var(--ink); font-weight: 500; white-space: nowrap; position: relative;
}
.nav a :deep(svg) { color: var(--muted); flex: none; }
.nav a:hover { background: var(--sunk); }
/* 选中：淡紫底 + 钢蓝字，左侧一道竖线 */
.nav a.on { background: var(--brand-weak); color: var(--brand-ink); }
.nav a.on :deep(svg) { color: var(--brand-ink); }
.nav a.on::before { content: ""; position: absolute; left: -12px; top: 10px; bottom: 10px; width: 3px; border-radius: 0 3px 3px 0; background: var(--brand-ink); }
.mini .nav a { justify-content: center; padding: 0; }
.mini .nav a span { display: none; }
.mini .nav a.on::before { left: -8px; }
.side-foot { margin-top: auto; display: flex; align-items: center; gap: 8px; font: 500 12px/1 var(--cond); color: var(--faint); padding: 0 14px; }
.mini .side-foot { justify-content: center; padding: 0; }
.mini .side-foot span:last-child, .mini .side-foot .scene { display: none; }
.side-foot .scene { margin-left: auto; text-decoration: none; font: inherit; }

.main { margin-left: var(--side); padding: 16px 18px 12px; min-width: 0; }
.mini .main { margin-left: 64px; }
.foot { text-align: center; color: var(--faint); font-size: 12.5px; padding: 22px 0 6px; }
.foot a:hover { color: var(--brand-ink); }
.scrim { display: none; }

@media (max-width: 860px) {
  .top { flex-wrap: wrap; height: auto; padding: 8px 12px; gap: 8px; }
  .brand, .mini .brand { width: auto; max-width: 160px; padding-left: 0; }
  .mini .brand :deep(.wm) { display: grid; }
  .crumb { display: none; }
  .search { order: 5; flex-basis: 100%; }
  .user { display: none; }
  .side, .mini .side { width: 240px; padding: 14px 12px; transform: translateX(-100%); transition: transform .2s ease; top: 0; z-index: 40; }
  .mini .nav a { justify-content: flex-start; padding: 0 14px; }
  .mini .nav a span { display: inline; }
  .drawer .side { transform: none; box-shadow: 8px 0 30px rgba(0, 0, 0, .18); }
  .scrim { display: block; position: fixed; inset: 0; background: rgba(10, 15, 25, .35); z-index: 35; }
  .main, .mini .main { margin-left: 0; padding: 12px 12px 10px; }
}
</style>
