<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import http, { isAdmin } from '../api.js'
import { datetime } from '../format.js'
import { ui } from '../state.js'
import { siteName, siteState } from '../site.js'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const client = ref('')
const hostname = ref('')
const page = ref(1)
const data = ref(null)
const error = ref('')
const source = ref('')
const file = ref(null)
const uploading = ref(false)
const importError = ref('')
const receipt = ref(null)
const selectedSite = computed(() => siteState.current || siteState.list[0]?.slug || 'default')
const windowed = computed(() => !!route.query.start && !!route.query.end)
let revision = 0
onBeforeUnmount(() => { revision++ })

async function load() {
  const current = ++revision
  data.value = null
  error.value = ''
  try {
    const { client, hostname, start, end } = route.query
    const rows = await http.get('/audit/requests', { params: { range: ui.range, client, hostname, start, end, page: page.value } })
    if (current === revision) data.value = rows
  } catch (e) { if (current === revision) error.value = e.message }
}
watch(() => [route.fullPath, ui.range], () => {
  client.value = route.query.client || ''
  hostname.value = route.query.hostname || ''
  page.value = 1
  load()
}, { immediate: true })
function filter() {
  router.replace({ query: { ...route.query, client: client.value.trim() || undefined, hostname: hostname.value.trim() || undefined } })
}
function clear() {
  router.replace({ query: { tab: 'requests', site: route.query.site } })
}
function turn(by) { page.value += by; load() }
async function upload() {
  const entry = file.value?.files[0]
  if (!entry || uploading.value) return
  importError.value = ''
  receipt.value = null
  if (entry.size > 1048576) { importError.value = t('flow.requests.limit'); return }
  uploading.value = true
  try {
    const response = await http.post('/audit/requests/import', entry, {
      params: { site: selectedSite.value, source: source.value.trim() },
      headers: { 'Content-Type': 'application/x-ndjson' },
    })
    if (!file.value) return
    receipt.value = response.processed
    file.value.value = ''
    page.value = 1
    await load()
  } catch (e) { importError.value = e.message } finally { uploading.value = false }
}
</script>

<template>
  <section class="panel">
    <div class="panel-b">
      <p class="muted small">{{ t('flow.requests.hint') }}</p>
      <details v-if="isAdmin">
        <summary>{{ t('flow.requests.importTo', { site: siteName(selectedSite) }) }}</summary>
        <form class="fields" @submit.prevent="upload">
          <label>{{ t('flow.requests.source') }}
            <input class="input" v-model="source" :disabled="uploading" placeholder="nginx-office" pattern="[a-z0-9][a-z0-9_\-]{0,63}" required />
          </label>
          <label>JSONL<input class="input" ref="file" type="file" :disabled="uploading" accept=".jsonl,.ndjson,.log,application/x-ndjson" required /></label>
          <button class="btn primary" :disabled="uploading">{{ t('flow.requests.import') }}</button>
        </form>
        <p class="small muted">{{ t('flow.requests.limit') }}</p>
        <p class="small" v-if="receipt !== null" role="status">{{ t('flow.requests.receipt', { n: receipt }) }}</p>
        <div class="err" v-if="importError" role="alert">{{ importError }}</div>
      </details>
      <form class="fields" @submit.prevent="filter">
        <label>{{ t('flow.requests.client') }}<input class="input" v-model="client" /></label>
        <label>{{ t('flow.requests.hostname') }}<input class="input" v-model="hostname" /></label>
        <button class="btn sm">{{ t('common.search') }}</button>
        <button v-if="route.query.client || route.query.hostname || windowed" type="button" class="btn sm" @click="clear">{{ t('flow.requests.clear') }}</button>
      </form>
      <p v-if="windowed" class="small muted">{{ datetime(Number(route.query.start)) }} – {{ datetime(Number(route.query.end) - 1) }}</p>
    </div>
    <div v-if="error" class="err" role="alert">{{ error }}</div>
    <div v-else-if="!data" class="empty">{{ t('common.loading') }}</div>
    <div v-else-if="!data.rows.length" class="empty">{{ t('flow.requests.empty') }}</div>
    <template v-else>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>{{ t('audit.log.time') }}</th><th>{{ t('flow.requests.client') }}</th><th>URL</th><th>HTTP</th><th>{{ t('flow.requests.source') }}</th></tr></thead>
        <tbody><tr v-for="r in data.rows" :key="r.key">
          <td>{{ datetime(r.time) }}</td><td class="addr">{{ r.client }}</td>
          <td class="url"><a v-if="/^https?:\/\//.test(r.url)" class="link" :href="r.url" target="_blank" rel="noopener noreferrer">{{ r.url }}</a><span v-else>{{ r.url }}</span></td>
          <td>{{ r.method }} · {{ r.status }}</td><td>{{ r.source }}</td>
        </tr></tbody>
      </table></div>
      <div class="panel-b pager" v-if="data.total > data.size">
        <button class="btn sm" :disabled="page <= 1" @click="turn(-1)">{{ t('rules.prevPage') }}</button>
        <span>{{ page }} / {{ Math.ceil(data.total / data.size) }}</span>
        <button class="btn sm" :disabled="page * data.size >= data.total" @click="turn(1)">{{ t('rules.nextPage') }}</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
summary { cursor: pointer; color: var(--brand-ink); }
.fields, .pager { display: flex; flex-wrap: wrap; align-items: end; gap: 10px; margin-top: 12px; }
.fields label { display: grid; gap: 4px; max-width: 100%; }
.url { min-width: 160px; max-width: 55ch; white-space: normal; overflow-wrap: anywhere; }
</style>
