<template>
  <div class="ipver">
    <section class="panel">
      <div class="panel-h">
        <h2>{{ t('hosts.ipver.title') }}</h2><span class="sp" />
        <RangeTabs />
      </div>
      <div class="panel-b">
        <div v-if="error" class="err" role="alert">{{ error }}</div>
        <div v-if="data?.hosts.total" class="summary">
          <div v-for="chart in charts" :key="chart.title">
            <h3 class="sec">{{ chart.title }}</h3>
            <div class="ring">
              <Chart :option="chart.option" height="100%" aria-hidden="true" />
              <div class="legend">
                <div v-for="item in chart.items" :key="item.name">
                  <i :style="{ background: item.color }" />{{ item.name }}
                  <b class="num">{{ chart.format(item.value) }}</b>
                  <span class="num muted">{{ pct(item.value / chart.total) }}</span>
                </div>
              </div>
            </div>
          </div>
          <dl>
            <div><dt>{{ t('hosts.ipver.hosts') }}</dt><dd class="num">{{ pct((data.hosts.v6_only + data.hosts.dual) / data.hosts.total) }}</dd></div>
            <div><dt>{{ t('hosts.ipver.share') }}</dt><dd class="num">{{ pct(data.v6.total / traffic) }}</dd></div>
            <div><dt>{{ t('hosts.ipver.totalDown') }}</dt><dd class="num">{{ bytes(data.v6.down) }}</dd></div>
            <div><dt>{{ t('hosts.ipver.totalUp') }}</dt><dd class="num">{{ bytes(data.v6.up) }}</dd></div>
          </dl>
        </div>
        <div v-else-if="data || loading" class="empty">{{ data ? t('common.empty') : t('common.loading') }}</div>
        <div v-if="data && data.unsplit > (traffic + data.unsplit) * 0.01" class="small faint">
          {{ t('overview.unsplit', { size: bytes(data.unsplit) }) }}
        </div>
      </div>
    </section>

    <section v-if="data?.hosts.total" class="panel">
      <div class="panel-b sec">
        {{ t('hosts.list') }}<span class="sp" />
        <button class="btn sm" :disabled="!shown.length" @click="exportRows"><Icon name="download" :size="15" />{{ t('common.export') }}</button>
      </div>
      <table class="tbl">
        <thead>
          <tr>
            <th>{{ t('hosts.ipver.host') }}</th>
            <th class="m-hide">{{ t('hosts.ip') }}</th>
            <th class="m-hide">{{ t('hosts.mac') }}</th>
            <th class="family">{{ t('hosts.ipver.family') }}</th>
            <th v-for="key in ['down', 'up', 'ratio']" :key="key" class="r sort"
                :aria-sort="sort.key === key ? (sort.desc ? 'descending' : 'ascending') : 'none'">
              <button type="button" class="th-b" @click="sortBy(key)">
                {{ t('hosts.ipver.' + key) }}{{ sort.key === key ? (sort.desc ? ' ↓' : ' ↑') : '' }}
              </button>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="h in shown" :key="h.key">
            <td>
              <router-link class="link" :to="`/hosts/${enc(h.key)}`">{{ h.name }}</router-link>
              <div v-if="h.ip && h.name !== h.ip" class="m-only addr faint small">{{ h.ip }}</div>
            </td>
            <td class="addr m-hide">{{ h.ip || '-' }}</td>
            <td class="addr faint m-hide">{{ h.mac || '-' }}</td>
            <td class="num">IPv4<br />IPv6</td>
            <td v-for="dir in ['down', 'up']" :key="dir" class="r num" :class="dir">
              {{ h.v4.total ? bytes(h.v4[dir]) : '-' }}<br />{{ h.v6.total ? bytes(h.v6[dir]) : '-' }}
            </td>
            <td class="r num">
              {{ pct(ratio(h)) }}
              <span class="bar"><i :style="{ width: pct(ratio(h)) }" /></span>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-if="!shown.length" class="empty">{{ t('common.empty') }}</div>
    </section>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef } from 'vue'
import { useI18n } from 'vue-i18n'
import { enc, getFresh } from '../api.js'
import { css, pieOption } from '../charts.js'
import { exportCsv } from '../csv.js'
import { bytes, pct } from '../format.js'
import { usePoll } from '../poll.js'
import { ui } from '../state.js'
import Chart from './Chart.vue'
import Icon from './Icon.vue'
import RangeTabs from './RangeTabs.vue'

const props = defineProps({ query: { type: String, default: '' } })
const { t } = useI18n()
const data = shallowRef(null)
// Hosts 按站点和时间范围重建本组件，旧请求不会覆盖新范围的数据。
const { loading, error } = usePoll(() => getFresh('/hosts-ipver', { range: ui.range }, r => { data.value = r }), 30000)
const traffic = computed(() => data.value.v4.total + data.value.v6.total)

function ring(title, items, total, format) {
  return { title, items, total, format, option: pieOption(items, { donut: true, legend: false, formatValue: format }) }
}
const charts = computed(() => {
  ui.theme
  const { v4, v6, hosts } = data.value
  const blue = css('--brand-ink'), orange = css('--pair-orange')
  return [
    ring(t('hosts.ipver.traffic'), [
      { name: 'IPv4', value: v4.total, color: blue },
      { name: 'IPv6', value: v6.total, color: orange },
    ], traffic.value, bytes),
    ring(t('hosts.ipver.stacks'), [
      { name: t('hosts.ipver.only4'), value: hosts.v4_only, color: blue },
      { name: t('hosts.ipver.dual'), value: hosts.dual, color: css('--accent') },
      { name: t('hosts.ipver.only6'), value: hosts.v6_only, color: orange },
    ], hosts.total, n => t('overview.hostsN', { n }, n)),
  ]
})

const ratio = h => h.v6.total / (h.v4.total + h.v6.total)
const sort = ref({ key: 'down', desc: true })
function sortBy(key) {
  sort.value = { key, desc: sort.value.key !== key || !sort.value.desc }
}
const shown = computed(() => {
  const q = props.query.trim().toLowerCase()
  const rows = data.value.rows.filter(h => !q || [h.name, h.ip, h.mac].some(v => v?.toLowerCase().includes(q)))
  const { key, desc } = sort.value
  const value = key === 'ratio' ? ratio : h => h.v4[key] + h.v6[key]
  return rows.sort((a, b) => (value(a) - value(b)) * (desc ? -1 : 1))
})

function exportRows() {
  exportCsv(`rosdpi-hosts-ipver-${ui.range}`, [
    { label: t('hosts.ipver.host'), value: h => h.name },
    { label: t('hosts.ip'), value: h => h.ip },
    { label: t('hosts.mac'), value: h => h.mac },
    ...['v4', 'v6'].flatMap(ver => ['down', 'up'].map(dir => ({
      label: `IP${ver} ${t('hosts.ipver.' + dir)} (B)`, value: h => h[ver][dir],
    }))),
    { label: t('hosts.ipver.ratio'), value: h => pct(ratio(h)) },
  ], shown.value)
}
</script>

<style scoped>
.ipver { container-type: inline-size; }
.panel + .panel { margin-top: 14px; }
.summary { display: grid; grid-template-columns: 1fr 1fr 240px; align-items: center; gap: 24px; }
.ring { display: grid; grid-template-columns: minmax(0, 38%) 1fr; align-items: center; gap: 12px; margin-top: 6px; }
.ring .chart { max-width: 158px; aspect-ratio: 1; justify-self: center; }
.legend { font-size: 14px; }
.legend > div, dl > div { display: flex; flex-wrap: wrap; gap: 2px 7px; align-items: baseline; padding: 5px 0; }
.legend i { width: 10px; height: 10px; border-radius: 3px; }
.legend b { margin-left: auto; white-space: nowrap; }
.legend .muted { min-width: 3.2em; text-align: right; }
dl { margin: 0; color: var(--muted); }
dl > div { justify-content: space-between; }
dl > div + div { border-top: 1px solid var(--line); }
dd { margin: 0; color: var(--accent); font-size: 19px; font-weight: 600; }
.tbl td:first-child, .tbl .addr { white-space: normal; overflow-wrap: anywhere; }
.tbl .link { font-weight: 600; }
.tbl td.num { line-height: 1.55; }
.bar { display: block; height: 3px; margin: 5px 0 0 auto; width: min(100%, 80px); background: var(--sunk); }
.bar i { display: block; height: 100%; background: var(--pair-orange); }
@container (max-width: 1020px) {
  .summary { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
  dl { grid-column: 1 / -1; }
  .tbl th, .tbl td { padding-inline: 6px; }
}
@container (max-width: 700px) {
  .summary { grid-template-columns: minmax(0, 1fr); }
  .ring { grid-template-columns: minmax(0, 34%) 1fr; }
  .m-hide { display: none; }
  .m-only { display: block; }
  .tbl { table-layout: fixed; }
  .tbl th, .tbl td { padding-inline: 3px; font-size: 13px; }
  .tbl th:first-child, .tbl td:first-child { padding-left: 10px; }
  .tbl th:last-child, .tbl td:last-child { padding-right: 10px; }
  .tbl th { font: 600 12px/1.3 var(--cond); white-space: normal; }
  .tbl .family { width: 44px; }
  .tbl .sort { width: 20%; }
  .tbl .th-b { display: block; width: 100%; text-align: right; min-height: 36px; }
}
</style>
