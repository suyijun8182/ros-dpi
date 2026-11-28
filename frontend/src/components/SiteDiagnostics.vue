<script setup>
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { ago, datetime } from '../format.js'

const props = defineProps({ site: { type: Object, required: true } })
const { t } = useI18n()
const apiState = computed(() => {
  if (!props.site.ros_enabled) return 'unconfigured'
  if (!props.site.ros_last_poll) return 'pending'
  return props.site.ros_ok ? 'connected' : 'failed'
})
function packetState(packet) {
  if (!packet.last_seen) return 'waiting'
  return packet.recent ? 'receiving' : 'quiet'
}
</script>

<template>
  <dl class="diagnostics">
    <div>
      <dt>RouterOS API</dt>
      <dd>
        <strong>{{ t('sites.diag.' + apiState) }}</strong>
        <small v-if="site.ros_last_success" :title="datetime(site.ros_last_success)">
          {{ t('sites.diag.lastSuccess', { time: ago(site.ros_last_success) }) }}
        </small>
      </dd>
    </div>
    <div v-for="kind in ['ipfix', 'tzsp']" :key="kind">
      <dt>{{ kind.toUpperCase() }}</dt>
      <dd>
        <strong>{{ t('sites.diag.' + packetState(site[kind])) }}</strong>
        <small v-if="site[kind].last_seen" :title="datetime(site[kind].last_seen)">
          {{ ago(site[kind].last_seen) }}<template v-if="site[kind].source_ip"> · {{ site[kind].source_ip }}</template>
        </small>
        <small v-if="kind === 'ipfix' && site.ipfix.recent && !site.receiving">{{ t('sites.diag.noRecords') }}</small>
      </dd>
    </div>
  </dl>
</template>

<style scoped>
.diagnostics { margin: 0 0 12px; padding-block: 8px; border-block: 1px solid var(--line); display: grid; gap: 7px; }
.diagnostics div { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; font-size: 13px; }
.diagnostics dt, .diagnostics small { color: var(--muted); }
.diagnostics dd { margin: 0; text-align: right; overflow-wrap: anywhere; }
.diagnostics strong { font-weight: 600; }
.diagnostics small { position: relative; display: block; }
</style>
