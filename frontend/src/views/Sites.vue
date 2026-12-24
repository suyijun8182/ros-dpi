<template>
  <div>
    <div class="page-h">
      <h1>{{ t('sites.allTitle') }}</h1>
      <span class="lead">{{ t('sites.allLead') }}</span>
      <span class="sp" />
      <RouterLink v-if="isAdmin" class="btn sm" :to="{ name: 'settings', query: { tab: 'system' }, hash: '#sites' }">{{ t('sites.diag.sources') }}</RouterLink>
    </div>

    <div v-if="error" class="err">{{ error }}</div>

    <div v-if="!rows.length && !error" class="empty">{{ loading ? t('common.loading') : t('sites.none') }}</div>
    <div class="grid cards">
      <article v-for="s in rows" :key="s.slug" class="panel card">
        <div class="panel-h">
          <h2><RouterLink :to="{ path: '/', query: { site: s.slug } }" :aria-label="t('sites.open', { name: s.name })">{{ s.name }}</RouterLink></h2>
          <span class="faint small slug">{{ s.slug }}</span>
          <span class="sp" />
          <span class="pill" :class="siteLevel(s)">{{ t('sites.state.' + LEVEL_TEXT[siteLevel(s)]) }}</span>
        </div>
        <div class="panel-b">
          <div class="rates">
            <div><span class="faint small">↓ {{ t('sites.down') }}</span><b class="num">{{ rate(s.rate_down) }}</b></div>
            <div><span class="faint small">↑ {{ t('sites.up') }}</span><b class="num">{{ rate(s.rate_up) }}</b></div>
          </div>
          <dl class="kv">
            <div><dt>{{ t('sites.today') }}</dt><dd class="num">{{ bytes(s.today.total) }}<span class="faint"> · ↓{{ bytes(s.today.down) }} ↑{{ bytes(s.today.up) }}</span></dd></div>
            <div><dt>{{ t('sites.online') }}</dt><dd class="num">{{ s.online }}</dd></div>
            <div v-if="s.identity"><dt>RouterOS</dt><dd>{{ s.identity }}</dd></div>
          </dl>
          <SiteDiagnostics v-if="s.enabled" :site="s" />
          <div class="apps" v-if="s.apps.length">
            <div v-for="a in s.apps" :key="a.id" class="app">
              <i :style="{ background: groupColor(a.group) }" /><span class="name">{{ appName(a) }}</span>
              <span class="meter"><i :style="{ width: (a.total / (s.apps[0].total || 1)) * 100 + '%', background: groupColor(a.group) }" /></span>
              <b class="num">{{ bytes(a.total) }}</b>
            </div>
          </div>
          <div v-else class="faint small">{{ t('sites.noTraffic') }}</div>
          <div v-if="s.ros_error" class="err small rerr">{{ s.ros_error }}</div>
        </div>
      </article>
    </div>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { isAdmin, getFresh } from '../api.js'
import SiteDiagnostics from '../components/SiteDiagnostics.vue'
import { appName, bytes, groupColor, rate } from '../format.js'
import { usePoll } from '../poll.js'
import { LEVEL_TEXT, siteLevel } from '../site.js'

const { t } = useI18n()
const rows = ref([])

const { loading, error } = usePoll(() => getFresh('/sites/overview', undefined, r => { rows.value = r.sites }), 10000)

</script>

<style scoped>
.cards { grid-template-columns: repeat(auto-fill, minmax(min(320px, 100%), 1fr)); }
.card { position: relative; text-align: left; font: inherit; color: inherit; padding: 0; border: 1px solid var(--line);
  display: flex; flex-direction: column; justify-content: flex-start; }
.card:hover { border-color: var(--brand-ink); }
.card:focus-within { outline: 2px solid var(--brand-ink); outline-offset: 2px; }
.card h2 a { color: inherit; text-decoration: none; }
.card h2 a::after { content: ''; position: absolute; inset: 0; }
.panel-h { display: flex; align-items: center; gap: 8px; }
.panel-h h2 { margin: 0; }
.slug { font-family: var(--cond); }
.rates { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }
.rates div { display: flex; flex-direction: column; gap: 2px; }
.rates b { font: 600 22px/1.1 var(--cond); }
.kv { margin: 0 0 12px; display: grid; gap: 6px; }
.kv div { display: flex; justify-content: space-between; gap: 10px; font-size: 13px; }
.kv dt { color: var(--muted); }
.kv dd { margin: 0; text-align: right; }
.rerr { position: relative; z-index: 1; margin-top: 10px; overflow-wrap: anywhere; user-select: text; cursor: text; }   /* 盖在整卡链接上面，才能选中复制 */
.apps { display: grid; gap: 6px; }
.app { display: grid; grid-template-columns: 8px minmax(0, 1fr) 70px auto; align-items: center; gap: 8px; font-size: 13px; }
.app > i { width: 8px; height: 8px; border-radius: 2px; }
.app .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.app .meter { height: 6px; background: var(--sunk); border-radius: 3px; overflow: hidden; }
.app .meter i { display: block; height: 100%; border-radius: 3px; }
.app b { font-weight: 600; font-size: 12.5px; }
</style>
