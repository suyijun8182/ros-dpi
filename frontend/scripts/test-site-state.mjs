// 用 Vue 自带的响应式 API 跑组件逻辑，不依赖浏览器。
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import * as vue from 'vue'
import { loadSites, resetSites, siteState } from '../src/site.js'

const { reactive, ref, nextTick } = vue
const calls = []
const http = {
  get(url) {
    return new Promise(resolve => calls.push({ url, resolve }))
  },
}
http.put = http.get
const auth = reactive({ token: 'first', username: 'alice' })
const route = reactive({ name: 'hosts', meta: {}, fullPath: '/' })
const dashboardTitle = ref('')
const env = {
  reactive, ref, shallowRef: vue.shallowRef, computed: vue.computed, watch: vue.watch,
  getFresh: async (url, params, apply) => apply(await http.get(url, { params })),
  auth, siteState, http, dashboardTitle, document: {}, useRoute: () => route, defineEmits: () => () => {},
  useRouter: () => ({}), useI18n: () => ({}), defineProps: () => ({ pages: [] }),
  onMounted() {}, onBeforeUnmount() {}, ui: { range: 'today' },
}

function run(file, exports) {
  const source = readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')
  const script = file.endsWith('.vue') ? source.split('<script setup>')[1].split('</script>')[0] : source
  const body = script.replace(/^import .*$/gm, '').replace(/^export /gm, '')
  return Function(...Object.keys(env), body + '\nreturn {' + exports + '}')(...Object.values(env))
}

const take = url => {
  const pos = calls.findIndex(x => x.url === url)
  assert.ok(pos >= 0, url)
  return calls.splice(pos, 1)[0].resolve
}
const meta = id => ({ scenario: 'enterprise', people: [{ id }], departments: [{ id }] })
const tick = () => new Promise(resolve => setImmediate(resolve))

siteState.current = 'office'
const { scene, loadScene, sceneScope } = run('scenario.js', 'scene, loadScene, sceneScope')
Object.assign(env, { scene, loadScene, sceneScope })
const initial = loadScene()
take('/people/meta')(meta(1))
await initial
const old = loadScene(true)
const finishOld = take('/people/meta')
siteState.current = 'home'
assert.equal(scene.people.length + scene.departments.length, 0)
assert.equal(scene.loaded, false)
const fresh = Promise.all([loadScene(), loadScene()])
take('/people/meta')(meta(2))
assert.equal(calls.length, 0)
await fresh
finishOld(meta(1))
await old
assert.equal(scene.people[0].id, 2)
auth.token = ''
assert.equal(scene.people.length + scene.departments.length, 0)
assert.equal(scene.id, 'enterprise')
auth.token = 'next'
const sites = loadSites(http)
resetSites()
take('/sites/mine')({ sites: [{ slug: 'old' }] })
await sites
assert.equal(siteState.list.length, 0)

const log = run('components/AccessLog.vue', 'who')
take('/audit/logs')({})
scene.people = [{ id: 5 }]
log.who.value = 5
await nextTick()
siteState.current = 'home'
await nextTick()
assert.equal(log.who.value, '')

const search = run('components/SearchBox.vue', 'q,res,loading')
for (const reset of [() => { search.q.value = '' }, () => { siteState.current = 'office' },
  () => { auth.token = 'another' }]) {
  search.q.value = 'abc'
  await new Promise(resolve => setTimeout(resolve, 210))
  reset()
  take('/search')({ hosts: [{ key: 'stale' }], apps: [] })
  await tick()
  assert.equal(search.q.value, '')
  assert.equal(search.loading.value, false)
  assert.equal(search.res.value.hosts.length, 0)
}

const app = run('App.vue', 'version,status')
const finish = () => [take('/health'), take('/auth/me'), take('/system'), take('/people/meta')]
const first = finish()
siteState.current = 'home'
await nextTick()
const second = finish()
function respond([health, me, sys, people], name) {
  health({ version: name })
  me({ role: name })
  sys({ dashboard_title: name, collector: { flow_ok: name === 'new' } })
  people(meta(name))
}
respond(second, 'new')
respond(first, 'stale')
await tick()
assert.deepEqual([app.version.value, app.status.value, dashboardTitle.value, auth.role], ['new', 'on', 'new', 'new'])
route.name = 'flow'
await nextTick()
assert.equal(calls.length, 0)
auth.token = 'last'
await nextTick()
respond(finish(), 'last')
await tick()
assert.deepEqual([dashboardTitle.value, auth.role, scene.people[0].id], ['last', 'last', 'last'])
const branding = run('components/BrandingSettings.vue', 'save')
const saved = branding.save()
siteState.current = 'office'
take('/settings')({ dashboard_title: 'old' })
await saved
assert.notEqual(dashboardTitle.value, 'old')
Object.assign(env, { location: { hostname: 'localhost' }, isAdmin: ref(false) })
route.query = {}
const settings = run('views/Settings.vue', 'sys, badge, sourceStates, sourceColors')
for (const key of ['singbox', 'adguard', 'mosdns', 'localdns', 'oxidns', 'smartdns', 'technitium']) {
  settings.sys.value = { [key]: { enabled: true, ok: false, last: 0, error: '' } }
  assert.equal(settings.badge.value.sources, false, key)
  assert.equal(settings.sourceStates.value[key], 'checking')
  assert.equal(settings.sourceColors.checking, 'grey')
  Object.assign(settings.sys.value[key], { error: 'timeout', last: 100 })
  assert.equal(settings.sourceStates.value[key], 'failed')
  assert.equal(settings.sourceColors.failed, 'bad')
  assert.equal(settings.badge.value.sources, true)
  Object.assign(settings.sys.value[key], { error: '', ok: true })
  assert.equal(settings.sourceStates.value[key], 'connected')
  assert.equal(settings.badge.value.sources, false)
}
console.log('Site and account changes, late responses, request counts and source states verified')
