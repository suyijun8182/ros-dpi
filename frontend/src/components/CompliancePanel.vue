<template>
  <!-- 日志与留存：Syslog 外发、各类数据的保留天数、数据库占用（参照深信服 AC 的日志中心 / 合规要求） -->
  <div v-if="c" class="grid g2 cp">
    <div class="grid">
      <div class="panel">
        <div class="panel-h"><h2>{{ t('cp.syslog') }}</h2><span class="sp" />
          <label class="sw"><input type="checkbox" v-model="c.syslog.enabled" :aria-label="t('cp.syslog')" /><span /></label></div>
        <div class="panel-b form">
          <div class="faint small">{{ t('cp.syslogHint') }}</div>
          <div class="row">
            <div class="field grow">
              <label for="syslog-host">{{ t('cp.host') }}</label>
              <input id="syslog-host" class="input addr" v-model="c.syslog.host" />
            </div>
            <div class="field w">
              <label for="syslog-port">{{ t('cp.port') }}</label>
              <input id="syslog-port" class="input num" type="number" min="1" max="65535" v-model.number="c.syslog.port" />
            </div>
            <div class="field w">
              <label for="syslog-proto">{{ t('cp.proto') }}</label>
              <select id="syslog-proto" class="input" v-model="c.syslog.proto"><option value="udp">UDP</option><option value="tcp">TCP</option></select>
            </div>
          </div>
          <div class="row">
            <label class="chk"><input type="checkbox" v-model="c.syslog.access" /> {{ t('cp.sendAccess') }}</label>
            <label class="chk"><input type="checkbox" v-model="c.syslog.events" /> {{ t('cp.sendEvents') }}</label>
          </div>
          <div class="faint small">{{ t('cp.format') }}</div>
          <div class="row"><button class="btn sm" @click="test" :disabled="!c.syslog.enabled || !c.syslog.host" :aria-describedby="c.syslog.enabled ? undefined : 'syslog-test-hint'">{{ t('nc.test') }}</button>
            <span v-if="!c.syslog.enabled" id="syslog-test-hint" class="muted small">{{ t('cp.testDisabled') }}</span>
            <span class="small" :class="msgOk ? 'okc' : 'err'" v-if="msg">{{ msg }}</span><span class="sp" />
            <span class="err small" v-if="err.syslog" role="alert">{{ err.syslog }}</span>
            <button class="btn sm primary" @click="save('syslog')">{{ saved === 'syslog' ? t('common.saved') : t('common.save') }}</button></div>
        </div>
      </div>
      <div class="panel">
        <div class="panel-h"><h2>{{ t('cp.retention') }}</h2></div>
        <div class="panel-b form">
          <div class="faint small">{{ t('cp.retentionHint') }}</div>
          <div class="ret">
            <label v-for="k in KEYS" :key="k">{{ t('cp.r.' + k) }}
              <span><input :id="'ret-' + k" class="input num" type="number" step="1" :min="lim(k)[0]" :max="lim(k)[1]" v-model.number="c.retention[k]" :aria-invalid="!inRange(k)" :aria-describedby="'ret-h-' + k" /> {{ t('cp.days') }}</span>
              <small :id="'ret-h-' + k" :class="inRange(k) ? 'faint' : 'err'">{{ t('cp.range', { min: lim(k)[0], max: lim(k)[1] }) }}</small></label>
          </div>
          <div class="row"><span class="err small" v-if="err.retention" role="alert">{{ err.retention }}</span><span class="sp" /><button class="btn sm primary" :disabled="!KEYS.every(inRange)" @click="save('retention')">{{ saved === 'retention' ? t('common.saved') : t('common.save') }}</button></div>
        </div>
      </div>
    </div>
    <div class="panel">
      <div class="panel-h"><h2>{{ t('cp.usage') }}</h2><span class="faint small" v-if="c.usage.total">{{ bytes(c.usage.total) }}</span></div>
      <div class="panel-b tbl-wrap">
        <table class="tbl mini">
          <thead><tr><th>{{ t('cp.table') }}</th><th class="r">{{ t('cp.rows') }}</th><th class="r" v-if="c.usage.dialect !== 'sqlite'">{{ t('cp.size') }}</th></tr></thead>
          <tbody><tr v-for="x in c.usage.tables.slice(0, 10)" :key="x.table"><td class="addr small">{{ x.table }}</td>
            <td class="r num">{{ x.rows.toLocaleString() }}</td><td class="r num" v-if="c.usage.dialect !== 'sqlite'">{{ bytes(x.bytes || 0) }}</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>
  <div v-else-if="loadErr" class="empty"><span class="err">{{ t('common.loadFail') }}：{{ loadErr }}</span>
    <button class="btn sm" @click="load">{{ t('common.retry') }}</button></div>
  <div v-else class="empty">{{ t('common.loading') }}</div>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import http from '../api.js'
import { bytes } from '../format.js'

const KEYS = ['log', 'event', 'minute', 'hour', 'day', 'domain']
const emit = defineEmits(['retention'])
const { t } = useI18n()
const lim = k => c.value.retention_limits[k]
const inRange = k => { const v = c.value.retention[k]; return Number.isInteger(v) && v >= lim(k)[0] && v <= lim(k)[1] }
const c = ref(null)
let savedRet = {}   // 已生效的保留天数，用来判断哪几项被调低
const err = reactive({ syslog: '', retention: '' })   // 错误显示在各自的卡片里
const saved = ref('')
const msg = ref('')
const msgOk = ref(false)
const loadErr = ref('')
async function load() {
  loadErr.value = ''
  try { c.value = await http.get('/compliance'); savedRet = { ...c.value.retention } } catch (e) { loadErr.value = e.message }
}
async function save(k) {
  err[k] = ''
  if (k === 'retention') {
    const lower = KEYS.filter(x => c.value.retention[x] < savedRet[x])
    if (lower.length && !confirm(t('cp.lowerConfirm') + '\n\n'
      + lower.map(x => `${t('cp.r.' + x)}: ${savedRet[x]} → ${c.value.retention[x]} ${t('cp.days')}`).join('\n'))) return
  }
  try {
    const r = await http.put('/compliance', { [k]: c.value[k] })
    c.value[k] = r[k]   // 只更新这张卡，另一张卡没保存的内容不动
    c.value.usage = r.usage
    if (k === 'retention') { savedRet = { ...r.retention }; emit('retention', r.retention) }
    saved.value = k
    setTimeout(() => (saved.value = ''), 1500)
  } catch (e) { err[k] = e.message }
}
async function test() {
  msg.value = ''
  try { await http.post('/compliance/syslog-test', c.value.syslog); msg.value = '✓ ' + t('nc.sent'); msgOk.value = true } catch (e) { msg.value = e.message; msgOk.value = false }
}
onMounted(load)
</script>

<style scoped>
.cp { align-items: start; }
.cp > .grid { grid-template-columns: minmax(0, 1fr); }
.row .err { overflow-wrap: anywhere; }
.ret small { font-size: 12px; }
.form { display: grid; gap: 10px; }
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.row .sp { flex: 1; }
.field { display: grid; gap: 4px; font-size: 13px; color: var(--muted); }
.grow { flex: 1 1 160px; min-width: 0; }
.w { width: 96px; }
.chk { display: inline-flex; gap: 6px; align-items: center; font-size: 13px; color: var(--muted); cursor: pointer; }
.okc { color: var(--ok-ink); }
.ret { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 8px 16px; }
.ret label { display: grid; gap: 4px; font-size: 13px; color: var(--muted); }
.ret span { display: flex; gap: 6px; align-items: center; color: var(--ink); }
.ret input { width: 90px; }
.mini { width: 100%; }
.mini td, .mini th { padding: 6px 8px; }
.mini td:first-child { white-space: normal; overflow-wrap: anywhere; }
.sw { position: relative; width: 38px; height: 22px; flex: none; cursor: pointer; }
.sw input { opacity: 0; width: 0; height: 0; }
.sw span { position: absolute; inset: 0; background: var(--line-strong); border-radius: 11px; transition: background .15s; }
.sw span::after { content: ""; position: absolute; left: 3px; top: 3px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: transform .15s; }
.sw input:checked + span { background: var(--ok); }
.sw input:checked + span::after { transform: translateX(16px); }
.sw input:focus-visible + span { outline: 2px solid var(--brand-ink); outline-offset: 2px; }
</style>
