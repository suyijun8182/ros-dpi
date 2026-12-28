<template>
  <div class="panel monitors">
    <div class="panel-b">
      <div class="info-bar">
        <span class="ic">i</span>
        <div><b>{{ t('flow.tab.monitor') }}</b><span>{{ t('monitor.intro') }}</span></div>
      </div>
      <div v-if="error || actionError" class="err" role="alert">{{ actionError || error }}</div>
      <div v-if="!rows && loading" class="empty">{{ t('common.loading') }}</div>
      <div v-else-if="rows && !rows.length" class="empty">
        <b>{{ t('monitor.empty') }}</b>
        <p>{{ t('monitor.examples') }}</p>
        <button v-if="isAdmin" class="btn primary" @click="edit()">{{ t('monitor.create') }}</button>
      </div>
      <div v-else-if="rows" class="sec mt">
        {{ t('range.' + ui.range) }} <span class="sp" />
        <button v-if="isAdmin" class="btn primary sm" :disabled="saving" @click="edit()">{{ t('monitor.create') }}</button>
      </div>
    </div>

    <div v-if="rows?.length" class="tbl-wrap">
      <table class="tbl list">
        <thead><tr>
          <th>{{ t('common.name') }}</th><th class="wide condition">{{ t('monitor.condition') }}</th>
          <th class="r">{{ t('common.rate') }}</th>
          <th class="r wide">↑ {{ t('common.up') }}</th><th class="r wide">↓ {{ t('common.down') }}</th>
          <th class="r">{{ t('common.total') }}</th><th class="wide">{{ t('monitor.last') }}</th>
          <th v-if="isAdmin" class="wide r actions">{{ t('monitor.actions') }}</th>
        </tr></thead>
        <tbody>
          <template v-for="m in rows" :key="m.id">
            <tr class="link" :class="{ disabled: !m.enabled }" @click="toggle(m.id)">
              <td class="wrap">
                <button class="th-b title" :aria-expanded="open === m.id" @click.stop="toggle(m.id)">
                  <Icon name="chevron" :size="15" :class="{ open: open === m.id }" />{{ m.name }}
                </button>
                <span v-if="!m.enabled" class="pill grey">{{ t('monitor.off') }}</span>
                <div class="narrow small muted">{{ condition(m) }}</div>
                <div class="narrow small faint">{{ ago(m.last) }}</div>
                <div v-if="isAdmin" class="narrow" @click.stop>
                  <button class="btn sm" :disabled="saving" @click="edit(m)">{{ t('common.edit') }}</button>
                  <button class="btn sm danger" :disabled="saving" @click="remove(m)">{{ t('common.delete') }}</button>
                </div>
              </td>
              <td class="wide wrap addr">{{ condition(m) }}</td>
              <td class="r num"><span class="up">↑{{ rate(m.rate_up) }}</span><br /><span class="down">↓{{ rate(m.rate_down) }}</span></td>
              <td class="wide r num up">{{ bytes(m.up) }}</td><td class="wide r num down">{{ bytes(m.down) }}</td>
              <td class="r num"><b>{{ bytes(m.total) }}</b>
                <div class="narrow"><span class="up">↑{{ bytes(m.up) }}</span><br /><span class="down">↓{{ bytes(m.down) }}</span></div>
              </td>
              <td class="wide small muted" :title="datetime(m.last)">{{ ago(m.last) }}</td>
              <td v-if="isAdmin" class="wide r" @click.stop>
                <button class="btn sm" :disabled="saving" @click="edit(m)"><Icon name="edit" :size="14" />{{ t('common.edit') }}</button>
                <button class="btn sm danger" :disabled="saving" @click="remove(m)">{{ t('common.delete') }}</button>
              </td>
            </tr>
            <tr v-if="open === m.id" class="sub">
              <td :colspan="isAdmin ? 8 : 7">
                <div v-if="detailError" class="err" role="alert">{{ detailError }}</div>
                <div v-else-if="!detail" class="empty">{{ t('common.loading') }}</div>
                <div v-else class="detail">
                  <div class="sec">{{ t('monitor.trend') }}</div>
                  <Chart :option="option" height="230px" />
                  <section v-for="kind in ['peers', 'live']" :key="kind">
                    <div class="sec">
                      {{ t('monitor.' + kind) }}
                      <template v-if="kind === 'peers'">
                        <span v-if="detail.peers_total > detail.peers.length" class="small faint">
                          {{ t('monitor.count', { total: detail.peers_total, n: detail.peers.length }) }}
                        </span>
                        <span class="sp" />
                        <button class="btn sm" :disabled="!detail.peers.length" @click="exportPeers">
                          <Icon name="download" :size="15" />{{ t('common.export') }} CSV
                        </button>
                      </template>
                    </div>
                    <div v-if="!detail[kind].length" class="empty">{{ t('common.empty') }}</div>
                    <div v-else class="tbl-wrap records">
                      <table class="tbl">
                        <thead><tr>
                          <th>{{ t('flow.host') }}</th><th>{{ t('monitor.src') }}</th><th>{{ t('monitor.dst') }}</th>
                          <th>{{ t('flow.port') }}</th><th class="r">↑ {{ t('common.up') }}</th><th class="r">↓ {{ t('common.down') }}</th>
                          <th v-if="kind === 'live'" class="r">{{ t('common.rate') }}</th>
                        </tr></thead>
                        <tbody>
                          <tr v-for="(p, i) in detail[kind]" :key="i">
                            <td class="wrap">
                              <router-link v-if="p.host" class="link" :to="'/hosts/' + enc(p.host)">{{ p.host_name }}</router-link>
                              <span v-else>{{ p.src === '*' ? t('monitor.overflow') : '—' }}</span>
                            </td>
                            <td class="addr">{{ p.src || '—' }}</td><td class="addr">{{ p.dst || '—' }}</td>
                            <td class="num">{{ p.src === '*' ? '—' : protocol(p.proto) }}
                              <span v-if="p.sport || p.dport">{{ p.sport || '–' }} → {{ p.dport || '–' }}</span>
                            </td>
                            <td class="r num up">{{ bytes(p.up) }}</td><td class="r num down">{{ bytes(p.down) }}</td>
                            <td v-if="kind === 'live'" class="r num"><span class="up">↑{{ rate(p.rate_up) }}</span><br /><span class="down">↓{{ rate(p.rate_down) }}</span></td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  </section>
                </div>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>

    <Modal :open="!!form && isAdmin" :title="t(form?.id ? 'monitor.edit' : 'monitor.create')" width="600px"
           :dismissible="!saving" @close="closeForm">
      <form v-if="form" class="editor" @submit.prevent="save">
        <p class="small muted">{{ t('monitor.hint') }}</p>
        <label>{{ t('common.name') }}<input class="input" v-model.trim="form.name" maxlength="64" required /></label>
        <div class="grid g2">
          <label>{{ t('monitor.proto') }}
            <select class="input" v-model="form.proto">
              <option :value="null">{{ t('monitor.any') }}</option>
              <option v-for="n in protocols" :key="n" :value="n">{{ protocol(n) }}</option>
              <option value="other">{{ t('monitor.other') }}</option>
            </select>
          </label>
          <label v-if="form.proto === 'other'">{{ t('monitor.number') }}
            <input class="input" type="number" v-model.number="form.number" required min="0" max="255" placeholder="0–255" />
          </label>
        </div>
        <div class="grid g2">
          <label v-for="(example, field) in examples" :key="field">{{ t('monitor.' + field) }}
            <input class="input" v-model.trim="form[field]" :placeholder="example" :maxlength="field.endsWith('port') ? 255 : 1024" />
          </label>
        </div>
        <label class="enable"><input type="checkbox" v-model="form.enabled" />{{ t('monitor.enabled') }}</label>
        <div v-if="formError" class="err" role="alert">{{ formError }}</div>
        <div class="buttons">
          <button class="btn" type="button" :disabled="saving" @click="closeForm">{{ t('common.cancel') }}</button>
          <button class="btn primary" :disabled="saving">{{ t('common.save') }}</button>
        </div>
      </form>
    </Modal>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import http, { enc, getFresh, isAdmin } from '../api.js'
import { trendOption } from '../charts.js'
import { exportCsv } from '../csv.js'
import { ago, bytes, datetime, rate } from '../format.js'
import { usePoll } from '../poll.js'
import { siteState } from '../site.js'
import { ui } from '../state.js'
import Chart from './Chart.vue'
import Icon from './Icon.vue'
import Modal from './Modal.vue'

const { t, locale } = useI18n()
const protocols = [6, 17, 1, 58, 47, 50]
const examples = { src: '192.168.88.10, 192.168.89.0/24', sport: '5000-5100', dst: '203.0.113.5, 2001:db8::/48', dport: '80,443,8000-8100' }
const protocol = n => n == null ? t('monitor.any') : ({ 6: 'TCP', 17: 'UDP', 1: 'ICMP', 58: 'ICMPv6', 47: 'GRE', 50: 'ESP' }[n] || 'IP/' + n)
function condition(m) {
  const any = t('monitor.any')
  const end = (ip, port) => (ip.includes(':') ? '[' + ip + ']' : ip || any) + ':' + (port || any)
  return protocol(m.proto) + ' ' + end(m.src, m.sport) + ' → ' + end(m.dst, m.dport)
}

// Flow 按站点和范围重新挂载本组件。固定请求参数，旧请求完成后也不能刷新到新站点。
const site = siteState.current
const params = { range: ui.range, ...(site && { site }) }
const rows = ref(null)
const open = ref(null)
const detail = ref(null)
const detailError = ref('')
const actionError = ref('')
let seq = 0
const { loading, error, reload } = usePoll(async () => {
  const my = seq
  await getFresh('/monitors', params, data => {
    if (my !== seq) return
    rows.value = data
    if (!data.some(m => m.id === open.value)) open.value = null
  })
  if (my === seq && open.value) await loadDetail(open.value)
}, 30000)

async function loadDetail(id) {
  const my = ++seq
  detailError.value = ''
  try {
    await getFresh('/monitors/' + id, params, data => {
      if (my === seq) detail.value = data
    })
  } catch (e) {
    if (my === seq) detailError.value = e.message
  }
}
function toggle(id) {
  seq++
  open.value = open.value === id ? null : id
  detail.value = null
  if (open.value) loadDetail(id)
}
const option = computed(() => {
  ui.theme; locale.value
  return detail.value && trendOption(detail.value.trend, detail.value.gran)
})

const form = ref(null)
const saving = ref(false)
const formError = ref('')
function edit(m = {}) {
  formError.value = ''
  const other = m.proto != null && !protocols.includes(m.proto)
  form.value = { id: m.id, name: m.name || '', enabled: m.enabled ?? true, proto: other ? 'other' : m.proto ?? null,
    number: other ? m.proto : '', src: m.src || '', sport: m.sport || '', dst: m.dst || '', dport: m.dport || '' }
}
function closeForm() {
  if (!saving.value) form.value = null
}
async function save() {
  if (saving.value) return
  saving.value = true
  formError.value = ''
  try {
    const { id, number, ...body } = form.value
    if (body.proto === 'other') body.proto = number
    if (id) await http.put('/monitors/' + id, body, { params: { site } })
    else await http.post('/monitors', body, { params: { site } })
    form.value = null
    seq++
    reload()
  } catch (e) { formError.value = e.message }
  finally { saving.value = false }
}
async function remove(m) {
  if (saving.value || !confirm(t('monitor.remove', { name: m.name }))) return
  saving.value = true
  actionError.value = ''
  try {
    await http.delete('/monitors/' + m.id, { params: { site } })
    seq++
    if (open.value === m.id) open.value = null
    reload()
  } catch (e) { actionError.value = e.message }
  finally { saving.value = false }
}

function exportPeers() {
  exportCsv('rosdpi-monitor-' + open.value, [
    { label: t('flow.host'), value: p => p.host_name },
    ...['src', 'sport', 'dst', 'dport'].map(k => ({ label: t('monitor.' + k), value: p => p[k] || '' })),
    { label: t('monitor.proto'), value: p => p.src === '*' ? '' : protocol(p.proto) },
    { label: t('common.up') + ' (B)', value: p => p.up }, { label: t('common.down') + ' (B)', value: p => p.down },
    { label: t('monitor.last'), value: p => datetime(p.last) },
  ], detail.value.peers)
}
</script>

<style scoped>
.monitors { container-type: inline-size; }
.empty p { max-width: 520px; margin: 10px auto 18px; }
.list { table-layout: fixed; }
.condition { width: 24%; }
.actions { width: 174px; }
.tbl .wrap, .tbl .sub > td { white-space: normal; overflow-wrap: anywhere; }
.tbl .wrap { max-width: 230px; }
.title { text-align: left; font-weight: 600; white-space: normal; overflow-wrap: anywhere; max-width: 100%; }
.list tr.link:hover { text-decoration: none; }
.title svg { flex: none; transition: transform .15s; }
.title .open { transform: rotate(90deg); }
.disabled { opacity: .58; }
.btn + .btn { margin-left: 6px; }
.sub > td { background: var(--sunk); }
.detail { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }
.records { background: var(--panel); border-radius: 10px; max-height: 360px; margin-top: 10px; }
.editor { display: grid; gap: 14px; }
.editor p { margin: 0; }
.editor label { display: grid; gap: 5px; min-width: 0; }
.editor .input { width: 100%; min-width: 0; }
.editor .enable, .buttons { display: flex; align-items: center; }
.buttons { justify-content: flex-end; }
.narrow { display: none; }
@container (max-width: 1040px) {
  .wide { display: none; }
  .narrow { display: block; margin-top: 4px; }
  /* 展开行的 colspan 仍包含隐藏列，窄屏下明确分成三列，避免挤掉速率和合计。 */
  .list, .list > thead, .list > tbody, .list > tbody > .sub, .sub > td { display: block; }
  .list > thead > tr, .list > tbody > .link {
    display: grid; grid-template-columns: 44% 29% 27%; align-items: center; border-bottom: 1px solid var(--line);
  }
  .list > tbody > .link > td, .list > thead th { border: none; min-width: 0; }
  .list .wrap { max-width: none; }
  .list > tbody > tr > td, .list > thead th { padding: 10px 6px; white-space: normal; overflow-wrap: anywhere; }
  .list > tbody > tr > td:first-child, .list > thead th:first-child { padding-left: 12px; }
  .list > tbody > tr > td:nth-child(6), .list > thead th:nth-child(6) { padding-right: 12px; }
  .narrow .btn { padding: 0 6px; margin: 3px 4px 0 0; }
}
@container (max-width: 400px) {
  .list > tbody > .link > .num { font-size: 13px; }
  .list > tbody > .link > td { padding-inline: 4px; }
  .list > tbody > .link > td:first-child { padding-left: 10px; }
  .list > tbody > .link > td:nth-child(6) { padding-right: 10px; }
  .narrow.small { font-size: 12px; }
}
</style>
