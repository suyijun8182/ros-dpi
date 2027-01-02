<template>
  <div>
    <div class="page-h">
      <div class="seg tabs" role="tablist">
        <button v-for="k in TABS" :key="k" role="tab" :aria-selected="tab === k" :class="{ on: tab === k }" @click="setTab(k)">
          {{ t('settings.tab.' + (k === 'system' && !isAdmin ? 'account' : k)) }}
          <span v-if="badge[k] && k === 'sources'" class="dot bad tdot" role="img" :aria-label="t('settings.tabAlert')" :title="t('settings.tabAlert')" />
          <span v-else-if="badge[k]" class="dot bad tdot" />
        </button>
      </div>
      <span class="sp" />
      <!-- 多站点：RouterOS、LAN / WAN、采集状态、接入向导都是当前站点的 -->
      <span v-if="siteState.multi && ['status', 'access', 'system'].includes(tab)" class="pill site-tag" :title="t('sites.perSiteHint')">
        {{ t('sites.current', { name: siteName(siteState.current) }) }}</span>
      <span class="faint small" v-if="sys">{{ t('settings.version') }} {{ sys.version }}</span>
    </div>
    <div class="panel" v-if="cfgErr">
      <div class="panel-b"><span class="err">{{ t('common.loadFail') }}：{{ cfgErr }}</span>
        <button class="btn sm" @click="loadCfg">{{ t('common.retry') }}</button></div>
    </div>

    <div class="panel" v-if="sys && tab === 'status'">
      <div class="panel-h">{{ t('settings.status') }}<span class="sp" /><button class="btn sm" @click="loadSys">{{ t('common.refresh') }}</button></div>
      <div v-if="s?.collector_invalid?.length" class="panel-b err" role="alert">
        {{ t(s.collector_blocked ? 'settings.collectorBlocked' : 'settings.collectorInvalid', { items: s.collector_invalid.join(', ') }) }}
      </div>
      <div class="panel-b grid g2">
        <div class="stc">
          <div class="st-h"><span class="dot" :class="sys.collector.flow_ok ? 'on' : 'warn'" />{{ t('settings.collector') }}
            <span class="faint">udp/{{ s?.ports.ipfix }}</span></div>
          <div class="kv"><span>{{ t('settings.flows') }}</span><b class="num">{{ sys.collector.flows.toLocaleString() }}</b></div>
          <div class="kv"><span>{{ t('settings.dropped') }}</span><span class="num">{{ sys.collector.flows_dropped.toLocaleString() }}</span></div>
          <div class="kv"><span>{{ t('settings.exporters') }}</span><span class="num">{{ Object.keys(sys.collector.exporters).join(', ') || '-' }}</span></div>
          <div class="kv"><span>{{ t('settings.last') }}</span><span>{{ ago(sys.collector.last_flow) }}</span></div>
        </div>
        <div class="stc">
          <div class="st-h"><span class="dot" :class="sys.dns.ok || sys.sni.ok ? 'on' : 'warn'" />{{ t('settings.dns') }}
            <span class="faint">udp/{{ s?.ports.tzsp }}</span></div>
          <div class="kv"><span>{{ t('settings.dnsAnswers') }}</span><b class="num">{{ sys.dns.answers.toLocaleString() }}</b></div>
          <div class="kv"><span>{{ t('settings.dnsEntries') }}</span><span class="num">{{ sys.dns.entries.toLocaleString() }}</span></div>
          <div class="kv"><span>{{ t('settings.last') }}</span><span>{{ ago(sys.dns.last) }}</span></div>
          <div class="kv" v-if="sys.dns.servers && sys.dns.servers.length"><span>{{ t('settings.dnsServers') }}</span>
            <span class="srv"><span v-for="x in sys.dns.servers.slice(0, 4)" :key="x.ip" class="num">{{ x.ip }} <span class="faint">{{ x.lan ? t('settings.dnsLan') : t('settings.dnsUpstream') }} · {{ x.answers.toLocaleString() }}</span></span></span></div>
          <div class="kv"><span>{{ t('settings.sni') }}</span><span class="num">TLS {{ sys.sni.tls.toLocaleString() }} · QUIC {{ sys.sni.quic.toLocaleString() }}</span></div>
          <div class="kv"><span>{{ t('settings.last') }} SNI</span><span>{{ ago(sys.sni.last) }}</span></div>
          <p class="faint small what">{{ t('settings.dnsWhat') }}</p>
        </div>
      </div>
      <RouterOsCard :status="sys.router" :config="s?.ros" @saved="routerSaved" />
      <div class="panel-b match" v-if="matchTotal">
        <div class="st-h">{{ t('settings.match') }}<span class="faint small">{{ t('settings.matchHint') }}</span></div>
        <div class="mbar"><i v-for="m in matchParts" :key="m.k" :class="m.k" :style="{ flexGrow: m.v }" :title="`${t('settings.matchKind.' + m.k)} ${pct(m.v / matchTotal)}`" /></div>
        <ul class="mlg"><li v-for="m in matchParts" :key="m.k"><span class="sw" :class="m.k" />{{ t('settings.matchKind.' + m.k) }} <b class="num">{{ pct(m.v / matchTotal) }}</b></li></ul>
      </div>
    </div>

    <!-- 运行状态加载失败：给出错误和重试，而不是空白面板 -->
    <div class="panel" v-else-if="sysErr && tab === 'status'">
      <div class="panel-b"><div class="err">{{ sysErr }}</div>
        <button class="btn sm mt" @click="loadSys">{{ t('common.refresh') }}</button></div>
    </div>

    <!-- 接入自检：读取 RouterOS 的 sniff-tzsp 规则（只读），检查目标端口 / 地址、是否停用、命中数 -->
    <div class="panel" v-if="sys && sys.ros_check && tab === 'access'" id="check">
      <div class="panel-h"><h2>{{ t('check.title') }}</h2><span class="faint small">{{ t('check.hint') }}</span></div>
      <div class="panel-b">
        <div v-if="!sys.ros_check.checked" class="muted small">{{ t('check.needRos') }}</div>
        <template v-else>
          <div class="tbl-wrap">
            <table class="tbl ck">
              <thead><tr><th>{{ t('check.rule') }}</th><th>{{ t('check.use') }}</th><th>{{ t('check.target') }}</th>
                <th class="r">{{ t('check.packets') }}</th><th>{{ t('check.state') }}</th></tr></thead>
              <tbody>
                <tr v-for="r in sys.ros_check.rules" :key="r.family + r.id">
                  <td><b>{{ r.comment || r.id }}</b> <span class="faint small">{{ r.family === 'ipv6' ? 'IPv6 ' : '' }}{{ r.chain }} · {{ r.protocol }}</span></td>
                  <td>{{ t('check.kind.' + r.kind) }}</td>
                  <td class="addr">{{ r.target }}:{{ r.target_port }}</td>
                  <td class="r num">{{ r.packets.toLocaleString() }}</td>
                  <td><span v-if="!r.problems.length" class="pill ok">{{ t('check.ok') }}</span>
                    <span v-for="p in r.problems" :key="p" class="pill bad">{{ t('check.problem.' + p) }}</span></td>
                </tr>
              </tbody>
            </table>
            <div v-if="!sys.ros_check.rules.length" class="empty">{{ t('check.none') }}</div>
          </div>
          <div v-if="fixes.length || sys.ros_check.issues.length" class="fixes">
            <div class="sec">{{ t('check.fixTitle') }}<span class="sp" />
              <button v-if="fixes.length" class="btn sm" @click="copyFix">{{ fixCopied ? t('settings.copied') : t('settings.copy') }}</button></div>
            <ul class="iss">
              <li v-for="c in sys.ros_check.issues.filter(c => c !== 'rule_problem')" :key="c">{{ t('check.issue.' + c) }}</li>
            </ul>
            <div class="err small" v-if="fixCopyFail" role="alert">{{ t('common.copyFail') }}</div>
            <pre class="code" v-if="fixes.length">{{ fixes.join('\n') }}</pre>
          </div>
        </template>
        <!-- 双重 NAT：一台终端占了大部分流量（debug25） -->
        <div v-if="sys.nat" class="fixes">
          <div class="sec"><span class="pill warn">{{ t('check.natTitle') }}</span></div>
          <p class="muted small">{{ t('rules.nat', { name: sys.nat.name, ip: sys.nat.ip, p: pct(sys.nat.share) }) }}</p>
        </div>
      </div>
    </div>

    <!-- 外部数据源 -->
    <div class="panel" v-if="s && tab === 'sources'" id="sources">
      <div class="panel-h"><h2>{{ t('sources.title') }}</h2><span class="faint small">{{ t('sources.hint') }}</span></div>
      <div class="panel-b src">
        <form class="src-form" @submit.prevent="saveSources">
          <div class="src-card site-box" v-if="siteState.multi">
            <div class="sec">{{ t('sites.integrationsSite') }}</div>
            <p class="faint small">{{ t('sites.integrationsHint') }}</p>
            <select class="input" v-model="src.integrations_site">
              <option v-for="x in siteState.list" :key="x.slug" :value="x.slug">{{ x.name }}</option>
            </select>
          </div>

          <div class="grp"><h3>{{ t('sources.grpLogs') }}</h3><span class="faint small">{{ t('sources.grpLogsHint') }}</span></div>
          <div class="source-picker">
            <div v-for="group in sourceGroups" :key="group.label" class="choices" role="group" :aria-label="t('sources.' + group.label)">
              <b>{{ t('sources.' + group.label) }}</b>
              <label v-for="item in group.items" :key="item.key">
                <input type="checkbox" v-model="src.log_sources" :value="item.key" @change="selectionChanged(item.key)" />
                {{ item.name }}
                <span v-if="src.log_sources.includes(item.key)" class="source-dot" role="img"
                      :class="sourceColors[stateOf(item.key)]" :aria-label="t('sources.' + stateOf(item.key))"
                      :title="t('sources.' + stateOf(item.key))" />
              </label>
            </div>
          </div>
          <div v-if="removed.length" class="small" role="status">{{ t('sources.disableHint') }}</div>
          <div v-if="!chosen.length" class="small faint">{{ t('sources.empty') }}</div>
          <div v-else class="src-grid logs">
            <section v-for="item in chosen" :key="item.key" class="src-card">
              <div class="sec">{{ item.name }}<span class="sp" />
                <span class="pill" :class="sourceColors[stateOf(item.key)]">{{ t('sources.' + stateOf(item.key)) }}</span>
              </div>
              <p class="why">{{ t('sources.' + item.key + 'Why') }}</p>
              <label :for="item.url">{{ t('sources.' + item.key + 'Url') }}</label>
              <input :id="item.url" class="input addr" v-model.trim="src[item.url]" :placeholder="item.example" autocomplete="off" />
              <template v-if="item.user">
                <label :for="item.user">{{ t(item.key === 'smartdns' ? 'sources.username' : 'sources.agUser') }}</label>
                <input :id="item.user" class="input" v-model.trim="src[item.user]" autocomplete="off" />
              </template>
              <template v-if="item.secret">
                <label :for="item.secret">{{ t('sources.' + item.secretLabel) }}</label>
                <div class="row">
                  <input :id="item.secret" class="input" type="password" v-model="src[item.secret]" autocomplete="new-password"
                         :placeholder="s.integrations[item.has] ? t('sources.secretKept') : ''" />
                  <button v-if="s.integrations[item.has]" type="button" class="btn sm" @click="clearSecret(item)">
                    {{ t(item.secretLabel === 'agPassword' ? 'sources.agClear' : 'sources.clearSecret') }}
                  </button>
                </div>
              </template>
              <template v-if="item.key === 'singbox'">
                <label for="sb-ips">{{ t('sources.proxyIps') }}</label>
                <input id="sb-ips" class="input addr" v-model.trim="src.proxy_ips" :placeholder="s.integrations.proxy_auto ? t('sources.proxyAuto', { ip: s.integrations.proxy_auto }) : '192.168.1.2'" />
                <div class="hint">{{ t('sources.proxyIpsHint') }}</div>
              </template>
              <div class="st" v-if="sys?.[item.key]?.enabled">
                <span>{{ t('settings.last') }} {{ ago(sys[item.key].last) }}</span>
                <template v-if="item.key === 'singbox'">
                  <span v-if="sys.singbox.version">{{ sys.singbox.version }}</span>
                  <span>{{ t('sources.conns', { n: sys.singbox.conns }) }}</span>
                  <span>{{ t('sources.counted', { b: bytes(sys.singbox.bytes) }) }}</span>
                </template>
                <span v-else>{{ t('sources.answers', { n: sys[item.key].answers.toLocaleString() }) }}</span>
                <div class="st-err" v-if="sys[item.key].error">{{ sys[item.key].error }}</div>
              </div>
              <div class="st" v-else>{{ t('sources.notSet') }}</div>
            </section>
          </div>

          <div class="grp"><h3>{{ t('sources.grpLibs') }}</h3><span class="faint small">{{ t('sources.grpLibsHint') }}</span></div>
          <div class="src-grid libs">
            <section class="src-card">
              <div class="sec">{{ t('sources.shareTitle') }}<span class="sp" />
                <span v-if="deploys && deploys.role === 'hub'" class="pill ok">{{ t('sources.shareHub') }}</span>
                <span v-else-if="!s.share_enabled" class="pill grey">{{ t('sources.off') }}</span>
                <span v-else-if="deploys && deploys.sync.ts" class="pill" :class="deploys.sync.ok ? 'ok' : 'bad'">
                  {{ deploys.sync.ok ? t('sources.connected') : t('sources.failed') }}</span>
                <span v-else class="pill grey">{{ t('sources.shareWait') }}</span></div>
              <p class="why" tabindex="0">{{ t('sources.shareWhy') }}</p>
              <div class="kpis" v-if="deploys && (deploys.sync.ts || deploys.sync.total != null)">
                <div v-if="deploys.sync.ts"><b>{{ (deploys.sync.community_ips || 0).toLocaleString() }}</b><span>{{ t('sources.kIp') }}</span></div>
                <div v-if="deploys.sync.ts"><b>{{ (deploys.sync.community_domains || 0).toLocaleString() }}</b><span>{{ t('sources.kDom') }}</span></div>
                <div v-if="deploys.sync.total != null"><b>{{ deploys.sync.total }}</b><span>{{ t('sources.kDeployed') }}</span></div>
                <div v-if="deploys.sync.total != null"><b class="on">{{ deploys.sync.online }}</b><span>{{ t('sources.kOnline') }}</span></div>
                <div v-if="deploys.role === 'hub'"><b>{{ deploys.sync.nets }}</b><span>{{ t('sources.shareNets') }}</span></div>
              </div>
              <div class="st-err" v-if="deploys && deploys.role === 'hub' && deploys.sync.total > 2 && deploys.sync.nets <= 1">{{ t('sources.shareNetsWarn') }}</div>
              <label class="chk">
                <input type="checkbox" :checked="src.share_enabled" @change="src.share_enabled = $event.target.checked" /> {{ t('sources.shareEnabled') }}
              </label>
              <template v-if="!deploys || deploys.role !== 'hub'">
                <label for="share-hub">{{ t('sources.shareHubUrl') }}</label>
                <input id="share-hub" class="input addr" v-model.trim="src.share_hub_url" autocomplete="off"
                       :placeholder="deploys ? deploys.default_hub_url : ''" />
                <div class="hint">{{ t('sources.shareHubHint') }}</div>
              </template>
              <div class="small" v-else>
                <b>{{ t('sources.shareHubUrl') }}</b>：<span class="addr">{{ deploys.hub_url || '—' }}</span>
              </div>
              <div class="st" v-if="deploys && deploys.sync.ts">
                <span>{{ t('settings.last') }} {{ ago(deploys.sync.ts) }}</span>
                <span>{{ t('sources.deployHint') }}</span>
                <div class="st-err" v-if="!deploys.sync.ok && deploys.sync.error">{{ deploys.sync.error }}</div>
              </div>
            </section>

            <section class="src-card">
              <div class="sec">{{ t('sources.asn') }}<span class="sp" />
                <span class="pill" :class="sys && sys.asn.rows ? 'ok' : 'grey'">{{ sys && sys.asn.rows ? t('sources.asnOn') : t('sources.off') }}</span></div>
              <p class="why" tabindex="0">{{ t('sources.asnWhy') }}</p>
              <div class="kpis" v-if="sys && sys.asn.rows">
                <div><b>{{ sys.asn.rows.toLocaleString() }}</b><span>{{ t('sources.kRanges') }}</span></div>
              </div>
              <div class="st" v-if="sys && sys.asn.rows"><span>{{ t('sources.kUpdated') }} {{ datetime(sys.asn.updated) }}</span></div>
              <div class="st" v-else-if="sys && sys.asn.error"><div class="st-err">{{ sys.asn.error }}</div></div>
            </section>
          </div>

          <div class="acts">
            <span class="err" role="alert" v-if="srcErr">{{ srcErr }}</span><span class="sp" />
            <button type="button" class="btn" @click="testSources" :disabled="testing">{{ testing ? t('setup.testing') : t('settings.test') }}</button>
            <button class="btn primary">{{ srcSaved ? t('common.saved') : t('common.save') }}</button>
          </div>
        </form>
      </div>
    </div>

    <UsersPanel v-if="tab === 'users'" />
    <ApiTokensPanel v-if="tab === 'users'" class="tok-panel" />
    <CompliancePanel v-if="tab === 'compliance'" @retention="r => s && (s.retention = r)" />

    <ScenePicker v-if="isAdmin && tab === 'system'" class="scene-pick" />
    <div class="panel" v-if="isAdmin && tab === 'system'" id="update">
      <div class="panel-h"><h2>{{ t('upd.title') }}</h2>
        <span v-if="upd?.available" class="pill ok">{{ t('upd.available', { v: upd.latest }) }}</span></div>
      <div class="panel-b form">
        <div v-if="upd" class="small muted">
          {{ t('upd.current', { v: upd.current }) }}<span v-if="!upd.supported"> · {{ t('upd.docker') }}</span>
          <span v-else-if="!upd.available"> · {{ t('upd.uptodate') }}</span>
        </div>
        <div v-else-if="updLoadErr" class="err small">{{ t('common.loadFail') }} · {{ updLoadErr }}</div>
        <div v-else class="small muted">{{ t('common.loading') }}</div>
        <div v-if="updErr" class="err small">{{ updErr }}</div>
        <div v-if="updMsg" class="muted small">{{ updMsg }}</div>
        <div v-if="upd?.failed" class="small"><span class="pill warn">v{{ upd.failed }}</span> {{ t('upd.rolledBack') }}</div>
        <div v-if="upd?.supported" class="auto-upd">
          <label class="toggle"><input id="app-auto-update" type="checkbox" :checked="upd.auto" :disabled="autoBusy" aria-describedby="auto-upd-hint" @change="setAutoUpdate($event.target)" /><span /></label>
          <div><label for="app-auto-update"><b>{{ t('upd.auto') }}</b></label>
            <div id="auto-upd-hint" class="faint small">{{ t('upd.autoHint', { tz: upd.tz }) }}</div></div>
        </div>
        <div v-if="upd?.supported && upd.available" class="acts">
          <span class="sp" />
          <button class="btn primary" :disabled="updating" @click="doUpdate">
            {{ updating ? t('upd.running') : t('upd.btn') }}</button>
        </div>
      </div>
    </div>
    <SitesPanel v-if="tab === 'system' && isAdmin" class="mb" @changed="loadCfg" />
    <BrandingSettings v-if="tab === 'system' && isAdmin && s" :title="s.dashboard_title" @saved="s = $event" />
    <div class="grid g2 sys" v-if="tab === 'system'">
      <div class="panel" v-if="s">
        <div class="panel-h">{{ t('settings.network') }}</div>
        <div class="panel-b form">
          <label>{{ t('settings.lan') }}</label>
          <textarea class="input" rows="5" v-model="lan" />
          <div class="faint small">{{ t('settings.lanHint') }}</div>
          <div v-if="s.lan_auto.length" class="small"><span class="muted">{{ t('settings.lanAuto') }}：</span>
            <span class="num faint">{{ s.lan_auto.join(', ') }}</span></div>
          <label>{{ t('settings.wan') }}</label>
          <select class="input" v-model="wan">
            <option value="">{{ t('settings.wanAuto') }}</option>
            <option v-for="i in s.interfaces" :key="i" :value="i">{{ i }}</option>
            <option v-if="wan && !s.interfaces.includes(wan)" :value="wan">{{ wan }}</option>
          </select>
          <div class="faint small">{{ t('settings.wanHint') }} <span v-if="s.wan_detected">{{ t('settings.wanDetected', { name: s.wan_detected }) }}</span></div>
          <div class="err" v-if="saveErr">{{ saveErr }}</div>
          <div><button class="btn primary" @click="save">{{ saved ? t('common.saved') : t('common.save') }}</button></div>
          <div class="faint small">{{ t('settings.retention') }}：{{ t('settings.retentionText', s.retention) }}</div>
          <div class="faint small" v-if="s.database">{{ t('settings.dbInfo', { db: `${s.database.user}@${s.database.host || ''}${s.database.port ? ':' + s.database.port : ''}/${s.database.database}` }) }}（{{ s.database.source === 'env' ? t('settings.dbFromEnv') : t('settings.dbFromWizard') }}）</div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-h">{{ t('settings.password') }}</div>
        <form class="panel-b form" @submit.prevent="changePw">
          <input type="text" autocomplete="username" :value="auth.username" hidden />
          <input class="input" type="password" v-model="pw.old" :placeholder="t('settings.oldPw')" autocomplete="current-password" />
          <input class="input" type="password" v-model="pw.new" :placeholder="t('settings.newPw')" autocomplete="new-password" />
          <div class="err" v-if="pwErr">{{ pwErr }}</div>
          <div><button class="btn" :disabled="!pw.old || pw.new.length < 6">{{ pwOk ? t('common.saved') : t('common.save') }}</button></div>
        </form>
      </div>
    </div>

    <div class="panel mt" id="guide" v-if="tab === 'access'">
      <div class="panel-h">{{ t('settings.guide') }}<span class="sp" /><button class="btn sm" @click="copy">{{ copied ? t('settings.copied') : t('settings.copy') }}</button></div>
      <div class="panel-b">
        <p class="muted guide">{{ t('settings.guideIntro', { ip: '<HOST_IP>' }) }}</p>
        <div class="ipin"><span class="muted small">HOST_IP</span><input class="input num" v-model="hostIp" /></div>
        <div class="err small" v-if="copyFail" role="alert">{{ t('common.copyFail') }}</div>
        <pre class="code">{{ guide }}</pre>
        <p class="small"><router-link class="link" to="/settings#ros-api">{{ t('settings.rosGuideNext') }}</router-link></p>
        <p class="faint small">{{ t('settings.guideNote') }}</p>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import http, { auth, isAdmin, setAuth, getFresh } from '../api.js'
import { copyText } from '../clipboard.js'
import RouterOsCard from '../components/RouterOsCard.vue'
import UsersPanel from '../components/UsersPanel.vue'
import ApiTokensPanel from '../components/ApiTokensPanel.vue'
import ScenePicker from '../components/ScenePicker.vue'
import CompliancePanel from '../components/CompliancePanel.vue'
import SitesPanel from '../components/SitesPanel.vue'
import BrandingSettings from '../components/BrandingSettings.vue'
import { siteName, siteState } from '../site.js'
import { ago, bytes, datetime, pct } from '../format.js'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const s = ref(null)
const sys = ref(null)
const sysErr = ref('')
const lan = ref('')
const wan = ref('')
const saved = ref(false)
const saveErr = ref('')
const pw = reactive({ old: '', new: '' })
const pwErr = ref('')
const pwOk = ref(false)
const copied = ref(false)
const hostIp = ref(location.hostname)

// 子标签写在地址栏 ?tab=；旧链接 /settings#guide 打开“接入与自检”
const TABS = computed(() => (isAdmin.value ? ['status', 'access', 'sources', 'system', 'compliance', 'users'] : ['status', 'system']))
const tab = computed(() => {
  const k = TABS.value.includes(route.query.tab) ? route.query.tab
    : route.hash === '#guide' || route.hash === '#check' ? 'access' : route.hash === '#sources' ? 'sources' : 'status'
  return TABS.value.includes(k) ? k : 'status'
})
// 等状态请求返回、卡片渲染后再定位；从同一页的接入向导跳过来也会触发。
watch(() => route.hash === '#ros-api' && tab.value === 'status' && !!sys.value, visible => {
  if (visible) document.getElementById('ros-api')?.scrollIntoView({ block: 'start' })
}, { flush: 'post' })
const setTab = k => router.replace({ query: k === 'status' ? {} : { tab: k } })
const testing = ref(false)
const sourceItems = [
  { key: 'singbox', name: 'sing-box', example: 'http://192.168.1.2:9090', secret: 'singbox_secret', secretLabel: 'sbSecret', has: 'has_secret' },
  { key: 'mosdns', name: 'MosDNS', example: 'http://192.168.1.3:9099' },
  { key: 'oxidns', name: 'OxiDNS', example: 'http://192.168.1.4:9088', user: 'oxidns_username', secret: 'oxidns_password' },
  { key: 'smartdns', name: 'SmartDNS', example: 'http://192.168.1.5:6080', user: 'smartdns_username', secret: 'smartdns_password' },
  { key: 'localdns', name: 'LocalDNS', example: 'http://192.168.88.248:9099' },
  { key: 'adguard', name: 'AdGuard Home', example: 'http://192.168.9.2:3000', user: 'adguard_username', secret: 'adguard_password' },
  { key: 'technitium', name: 'Technitium DNS', example: 'http://192.168.1.6:5380', secret: 'technitium_token', secretLabel: 'apiToken' },
].map(item => ({ url: item.key + '_url', has: 'has_' + item.secret, secretLabel: 'agPassword', ...item }))
const sourceGroups = [
  { label: 'proxyGroup', items: sourceItems.slice(0, 1) },
  { label: 'dnsGroup', items: sourceItems.slice(1) },
]
const stateOf = key => sourceStates.value[key] === 'off' ? 'checking' : sourceStates.value[key]
const sourceColors = { off: 'grey', checking: 'grey', connected: 'ok', failed: 'bad' }
const sourceStates = computed(() => {
  const states = {}
  for (const { key } of sourceItems) {
    const source = sys.value?.[key]
    states[key] = !source?.enabled ? 'off' : source.error ? 'failed' : source.ok ? 'connected' : 'checking'
  }
  return states
})
// 测试超时后只刷新状态，不重复触发轮询。
watch([sourceStates, tab, testing], ([states, current, busy], _, cleanup) => {
  if (!busy && current === 'sources' && Object.values(states).includes('checking')) {
    const timer = setTimeout(loadSys, 3000)
    cleanup(() => clearTimeout(timer))
  }
})
// 有问题的标签页上标一个红点
const badge = computed(() => ({
  access: !!(sys.value && sys.value.ros_check && sys.value.ros_check.checked && sys.value.ros_check.rules.some(r => r.problems.length)),
  sources: Object.values(sourceStates.value).includes('failed'),
}))

async function loadSys() {
  sysErr.value = ''
  try {
    await getFresh('/system', undefined, r => { sys.value = r })
    // 接入向导的 HOST_IP：多站点时用站点登记的“平台地址（从该站点看）”；
    // 其次用 RouterOS 上已经在正常工作的 DNS 镜像规则的目标地址
    const tgt = sys.value.ros_check && sys.value.ros_check.target
    if (tgt && hostIp.value === location.hostname) hostIp.value = tgt
  } catch (e) { sysErr.value = e.message }
}
const matchParts = computed(() => (sys.value ? ['proxy', 'conn', 'pair', 'ip', 'none'].map(k => ({ k, v: sys.value.match[k] || 0 })) : []))
const matchTotal = computed(() => matchParts.value.reduce((n, m) => n + m.v, 0))
const cfgErr = ref('')
async function loadCfg() {
  cfgErr.value = ''
  try {
    s.value = await http.get('/settings')
    lan.value = s.value.lan_cidrs.split(',').join('\n')
    wan.value = s.value.wan_interface
    if (siteState.multi && s.value.site_platform_addr) hostIp.value = s.value.site_platform_addr
    fillSources()
  } catch (e) { cfgErr.value = e.message }
}
onMounted(() => {
  if (route.hash === '#sites') document.getElementById('sites')?.scrollIntoView({ block: 'start' })
  loadSys()
  if (!isAdmin.value) return  // 普通用户看不到系统配置
  loadCfg()
})

// ---------- 外部数据源 ----------
const src = reactive({ log_sources: [] })
const chosen = computed(() => sourceItems.filter(item => src.log_sources.includes(item.key)))
const removed = ref([])
const deploys = ref(null)
const srcErr = ref('')
const srcSaved = ref(false)
function selectionChanged(key) {
  srcErr.value = ''
  srcSaved.value = false
  if (src.log_sources.includes(key)) removed.value = removed.value.filter(k => k !== key)
  else removed.value.push(key)
}
function fillSources() {
  const i = s.value.integrations
  removed.value = []
  Object.assign(src, { log_sources: [...i.log_sources], proxy_ips: i.proxy_ips, integrations_site: i.site || 'default',
                       share_enabled: !!s.value.share_enabled, share_hub_url: s.value.share_hub_url || '' })
  for (const item of sourceItems) {
    src[item.url] = i[item.url] || ''
    if (item.user) src[item.user] = i[item.user] || ''
    if (item.secret) src[item.secret] = ''
  }
}
async function saveSources() {
  srcErr.value = ''
  const body = { log_sources: src.log_sources, share_enabled: src.share_enabled, share_hub_url: src.share_hub_url }
  if (siteState.multi) body.integrations_site = src.integrations_site
  // 收起的卡片不提交，保留原来的地址和凭据。
  for (const item of chosen.value) {
    if (!src[item.url]) {
      srcErr.value = t('sources.needUrl', { name: item.name })
      document.getElementById(item.url)?.focus()
      return
    }
    body[item.url] = src[item.url]
    if (item.key === 'singbox') body.proxy_ips = src.proxy_ips
    if (item.user) body[item.user] = src[item.user]
    if (item.secret && src[item.secret]) body[item.secret] = src[item.secret]
  }
  try {
    s.value = await http.put('/settings', body)
    fillSources()
    srcSaved.value = true
    setTimeout(() => (srcSaved.value = false), 1500)
    await testSources()
    setTimeout(loadDeploys, 3000)   // 打开共享开关后后台立刻同步一轮，稍后刷新状态
  } catch (e) { srcErr.value = e.message }
}
async function clearSecret(item) {
  try {
    s.value = await http.put('/settings', { [item.secret]: '' })
    src[item.secret] = ''
    await loadSys()
  } catch (e) { srcErr.value = e.message }
}
async function testSources() {
  testing.value = true
  try {
    const r = await http.post('/integrations/test', null, { timeout: 20000 })
    if (sys.value) Object.assign(sys.value, r)
  } catch (e) { srcErr.value = e.message } finally { testing.value = false }
}

// 版本更新的状态要在下面的 watch（immediate）之前声明：直接打开 ?tab=system 时 watch 立刻调用 loadUpdate
const upd = ref(null)
const updErr = ref('')
const updLoadErr = ref('')
const updMsg = ref('')
const updating = ref(false)
// 社区共享库显示在“外部数据源”页：以前只在“系统”页加载共享状态，外部数据源页一直显示“等待首次同步”
watch(tab, v => {
  if (!isAdmin.value) return
  if (v === 'system') loadUpdate()
  if (v === 'sources') loadDeploys()
}, { immediate: true })

async function save() {
  saveErr.value = ''
  try {
    s.value = await http.put('/settings', { lan_cidrs: lan.value, wan_interface: wan.value })
    saved.value = true
    setTimeout(() => (saved.value = false), 1500)
  } catch (e) { saveErr.value = e.message }
}

// ---------- 版本更新（debug18：Linux 二进制一键自更新） ----------
async function loadUpdate() {
  updLoadErr.value = ''
  try { upd.value = await http.get('/system/update') } catch (e) {
    upd.value = null
    updLoadErr.value = e.message
  }
}
async function loadDeploys() {
  try { deploys.value = await http.get('/system/deployments') } catch (e) { deploys.value = null }
}
const autoBusy = ref(false)
async function setAutoUpdate(box) {
  updErr.value = ''
  autoBusy.value = true
  try {
    await http.put('/settings', { app_auto_update: box.checked })
    upd.value.auto = box.checked
  } catch (e) { box.checked = upd.value.auto; updErr.value = e.message } finally { autoBusy.value = false }
}
async function doUpdate() {
  if (!confirm(t('upd.confirm'))) return
  updating.value = true
  updErr.value = ''
  updMsg.value = ''
  try {
    const r = await http.post('/system/update', null, { timeout: 600000 })   // 下载 + 校验几十 MB 的二进制，给足 10 分钟
    updMsg.value = r.message || t('upd.done')
  } catch (e) { updErr.value = e.message } finally { updating.value = false }
}

let routerRefresh
function routerSaved(settings) {
  s.value = settings
  loadCfg()
  loadSys()
  clearTimeout(routerRefresh)
  routerRefresh = setTimeout(loadSys, 2000)
}
onBeforeUnmount(() => clearTimeout(routerRefresh))

async function changePw() {
  pwErr.value = ''
  try {
    const r = await http.post('/auth/password', { old_password: pw.old, new_password: pw.new })
    // 后端换发了新版本 token：当前会话继续用，不会被踢回登录页（其它设备的旧 token 已失效）
    if (r && r.token) setAuth(r.token, r.username || auth.username, r.role || auth.role)
    pw.old = pw.new = ''
    pwOk.value = true
    setTimeout(() => (pwOk.value = false), 1500)
  } catch (e) { pwErr.value = e.message }
}

const guide = computed(() => {
  const ip = hostIp.value || '<HOST_IP>'
  const p = s.value?.ports || { ipfix: 2055, tzsp: 37008 }
  // 登记的是 NAT 后平台看到的来源，不能用它替路由器选择本地 src-address。
  const multi = siteState.multi
  const src = multi ? ((s.value?.site_sources || [])[0] || '<SRC_IP>') : ''
  const multiNote = multi ? `# ${t('sites.guideNote', { name: siteName(siteState.current), src })}
` : ''
  return `${multiNote}# 1. 流量采集（IPFIX）
/ip traffic-flow set enabled=yes interfaces=all active-flow-timeout=1m inactive-flow-timeout=15s
/ip traffic-flow target add dst-address=${ip} port=${p.ipfix} version=ipfix

# 2. DNS 嗅探（应用识别）：只镜像 DNS 应答，用来知道"远端 IP 是哪个域名"
#    output：路由器自己当 DNS 服务器时发给终端的应答
#    forward：终端直连外部 DNS 的应答；内网自建 DNS（AdGuard/Pi-hole 等）向上游查询拿到的应答也走这里
#    内网自建 DNS 的上游必须是普通 DNS（udp/53），上游用 DoH/DoT 时路由器看不到域名
/ip firewall mangle add chain=output protocol=udp src-port=53 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-DNS
/ip firewall mangle add chain=forward protocol=udp src-port=53 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-DNS

# 3. SNI 识别（推荐）：镜像每条 HTTPS / QUIC 连接开头的握手包，按连接认出访问的域名
#    终端用加密 DNS（DoH）时 DNS 嗅探失效，靠它补上；同一个 CDN IP 上的不同网站也能分清
/ip firewall mangle add chain=forward protocol=tcp dst-port=443 connection-bytes=0-4000 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-SNI
/ip firewall mangle add chain=forward protocol=udp dst-port=443 connection-bytes=0-4000 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-SNI

# 3b. 路由器开了 IPv6 时（国内宽带默认都有）：IPv6 的 DNS 应答和握手只经过 /ipv6 firewall mangle，再加一份
#     镜像包照样发到 ROS-DPI 的 IPv4 地址；ROS 提示 sniff-target 无效时改填 ROS-DPI 的 IPv6 地址
/ipv6 firewall mangle add chain=output protocol=udp src-port=53 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-DNS
/ipv6 firewall mangle add chain=forward protocol=udp src-port=53 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-DNS
/ipv6 firewall mangle add chain=forward protocol=tcp dst-port=443 connection-bytes=0-4000 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-SNI
/ipv6 firewall mangle add chain=forward protocol=udp dst-port=443 connection-bytes=0-4000 action=sniff-tzsp sniff-target=${ip} sniff-target-port=${p.tzsp} comment=ROSDPI-SNI

# 3c. 开了 FastTrack 时：让每条连接的前 10KB 不走 FastTrack，握手才镜像得到（没有 FastTrack 规则时这两条什么也不改）
/ip firewall filter set [find action=fasttrack-connection] connection-bytes=10000-0
/ipv6 firewall filter set [find action=fasttrack-connection] connection-bytes=10000-0

# 4. 只读 API 账号（可选，用于主机名、WAN 速率）
/user group add name=rosdpi policy=read,rest-api,api,!write,!policy,!sensitive
/user add name=rosdpi group=rosdpi password=<强密码> address=${ip}
/ip service set www-ssl certificate=<CERTIFICATE_NAME> disabled=no
# ${t('settings.rosHttpNote')}`
})

// 按自检结果生成修改命令：有注释时按注释定位，没有就用规则编号
const fixes = computed(() => {
  const c = sys.value?.ros_check
  if (!c || !c.checked) return []
  const out = []
  for (const r of c.rules) {
    if (!r.problems.length) continue
    const base = r.family === 'ipv6' ? '/ipv6 firewall mangle' : '/ip firewall mangle'
    const sel = r.comment ? `[find comment="${r.comment}"]` : r.id
    if (r.problems.includes('disabled')) out.push(`${base} enable ${sel}`)
    const sets = []
    if (r.problems.includes('port')) sets.push(`sniff-target-port=${c.port}`)
    if (r.problems.includes('target') && c.target) sets.push(`sniff-target=${c.target}`)
    if (sets.length) out.push(`${base} set ${sel} ${sets.join(' ')}`)
  }
  const tgt = c.target || hostIp.value || '<HOST_IP>'
  const tail = `action=sniff-tzsp sniff-target=${tgt} sniff-target-port=${c.port} comment=ROSDPI-SNI`
  if (c.issues.includes('no_sni')) {
    out.push(`/ip firewall mangle add chain=forward protocol=tcp dst-port=443 connection-bytes=0-4000 ${tail}`)
    out.push(`/ip firewall mangle add chain=forward protocol=udp dst-port=443 connection-bytes=0-4000 ${tail}`)
  } else if (c.issues.includes('no_quic')) {
    out.push(`/ip firewall mangle add chain=forward protocol=udp dst-port=443 connection-bytes=0-4000 ${tail}`)
  }
  if (c.issues.includes('no_ipv6')) {
    // IPv6 再加一份同样的 DNS / SNI 嗅探（镜像包仍发到 ROS-DPI 的 IPv4 地址）
    const dns = `action=sniff-tzsp sniff-target=${tgt} sniff-target-port=${c.port} comment=ROSDPI-DNS`
    out.push(`/ipv6 firewall mangle add chain=output protocol=udp src-port=53 ${dns}`)
    out.push(`/ipv6 firewall mangle add chain=forward protocol=udp src-port=53 ${dns}`)
    out.push(`/ipv6 firewall mangle add chain=forward protocol=tcp dst-port=443 connection-bytes=0-4000 ${tail}`)
    out.push(`/ipv6 firewall mangle add chain=forward protocol=udp dst-port=443 connection-bytes=0-4000 ${tail}`)
  }
  // 每条连接的前 10KB 走正常路径（握手能被镜像），之后照常 FastTrack
  if (c.issues.includes('fasttrack')) out.push('/ip firewall filter set [find action=fasttrack-connection] connection-bytes=10000-0')
  if (c.issues.includes('fasttrack6')) out.push('/ipv6 firewall filter set [find action=fasttrack-connection] connection-bytes=10000-0')
  return [...new Set(out)]
})
const fixCopied = ref(false)
const fixCopyFail = ref(false)
const copyFail = ref(false)
async function copyFix() {
  fixCopied.value = await copyText(fixes.value.join('\n'))
  fixCopyFail.value = !fixCopied.value
  setTimeout(() => (fixCopied.value = false), 1500)
}

async function copy() {
  copied.value = await copyText(guide.value)
  copyFail.value = !copied.value
  setTimeout(() => (copied.value = false), 1500)
}
</script>

<style scoped>
.scene-pick { margin-bottom: 16px; }
.tok-panel { margin-top: 16px; }
.mt { margin-top: 14px; }
.mb { margin-bottom: 14px; }
.site-tag { margin-right: 10px; }
.small { font-size: 12.5px; }
.auto-upd { display: flex; gap: 12px; align-items: flex-start; }
.toggle { position: relative; width: 38px; height: 22px; flex: none; cursor: pointer; }
.toggle input { opacity: 0; width: 0; height: 0; }
.toggle span { position: absolute; inset: 0; background: var(--line-strong); border-radius: 11px; transition: background .15s; }
.toggle span::after { content: ""; position: absolute; left: 3px; top: 3px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: transform .15s; }
.toggle input:checked + span { background: var(--ok); }
.toggle input:checked + span::after { transform: translateX(16px); }
.toggle input:focus-visible + span { outline: 2px solid var(--brand-ink); outline-offset: 2px; }
.stc { display: flex; flex-direction: column; gap: 6px; font-size: 13px; min-width: 0; }
.tdot { width: 6px; height: 6px; margin-left: 4px; vertical-align: top; }
.sys { align-items: start; }
.st-h { display: flex; align-items: center; gap: 8px; font-weight: 600; margin-bottom: 4px; }
.kv { display: flex; justify-content: space-between; gap: 12px; color: var(--muted); }
.kv > :last-child { color: var(--text); text-align: right; overflow: hidden; text-overflow: ellipsis; }
.srv { display: flex; flex-direction: column; align-items: flex-end; }
.what { margin: 6px 0 0; line-height: 1.5; }
.src-form { display: flex; flex-direction: column; gap: 14px; }
.grp { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-top: 4px; }
.grp h3 { margin: 0; font: 600 13px/1.3 var(--sans); color: var(--muted); letter-spacing: .02em; }
.src-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.src-grid.libs { grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); }
.src-card { display: flex; flex-direction: column; gap: 7px; min-width: 0; padding: 14px 16px; border: 1px solid var(--line); border-radius: 10px; background: var(--panel); }
.src-card .why { margin: 0 0 2px; font-size: 12.5px; line-height: 1.55; color: var(--faint);
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.src-card .why:hover, .src-card .why:focus { -webkit-line-clamp: unset; }
@media (hover: none) { .src-card .why { -webkit-line-clamp: unset; } }
.src-card label { font-size: 12.5px; color: var(--muted); margin-top: 4px; }
.src-card .hint { font-size: 12px; color: var(--faint); line-height: 1.5; }
.src-card .row { display: flex; gap: 8px; }
.src-card .row .input { flex: 1; min-width: 0; }
.source-picker, .choices, .choices label { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 14px; }
.source-picker { gap: 8px 24px; font-size: 13px; }
.choices b { color: var(--muted); }
.choices label { gap: 6px; cursor: pointer; min-height: 32px; }
.choices input { accent-color: var(--accent); margin: 0; }
.choices input:focus-visible { outline: 2px solid var(--focus); outline-offset: 3px; }
.source-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--faint); }
.source-dot.ok { background: var(--ok); }
.source-dot.bad { background: var(--bad); }
.logs .why { display: block; }
.logs .src-card { overflow-wrap: anywhere; }
@media (max-width: 600px) {
  .choices { width: 100%; }
  .choices b { flex-basis: 100%; }
}
.src-card .chk { display: flex; gap: 6px; align-items: center; cursor: pointer; color: var(--ink); }
/* 状态行固定在卡片底部，左右卡片对齐 */
.src-card .st { margin-top: auto; padding-top: 10px; border-top: 1px dashed var(--line); display: flex; flex-wrap: wrap; gap: 4px 14px;
  font-size: 12px; color: var(--muted); }
.src-card > .sec + .why + label { margin-top: 0; }
.st-err { flex-basis: 100%; font-size: 12px; color: var(--bad-ink); background: color-mix(in srgb, var(--alert) 8%, transparent);
  border-radius: 6px; padding: 5px 8px; word-break: break-all; }
.kpis { display: flex; flex-wrap: wrap; gap: 8px; }
.kpis > div { flex: 1 1 90px; display: flex; flex-direction: column; gap: 2px; padding: 8px 10px; border-radius: 8px; background: var(--sunk); }
.kpis b { font: 600 17px/1.2 var(--sans); color: var(--ink); font-variant-numeric: tabular-nums; }
.kpis b.on { color: var(--up); }
.kpis span { font-size: 11.5px; color: var(--muted); }
.acts { grid-column: 1 / -1; display: flex; gap: 10px; align-items: center; }
.acts .sp { flex: 1; }
.src .acts { position: sticky; bottom: 0; z-index: 2; margin: 0 -18px -18px; padding: 12px 18px; background: var(--panel);
  border-top: 1px solid var(--line); border-radius: 0 0 var(--r) var(--r); flex-wrap: wrap; }
.src .acts .err { overflow-wrap: anywhere; }
.src-card .addr { overflow-wrap: anywhere; }
@media (max-width: 860px) { .src-grid, .src-grid.libs { grid-template-columns: 1fr; } }
.ck .pill { margin-right: 4px; }
.fixes { margin-top: 14px; display: grid; gap: 10px; }
.iss { margin: 0; padding-left: 20px; display: grid; gap: 4px; font-size: 13.5px; }
.match { border-top: 1px solid var(--line); margin-top: 4px; }
.match .st-h { gap: 10px; }
.mbar { display: flex; gap: 2px; height: 10px; margin: 6px 0 8px; }
.mbar i { display: block; border-radius: 3px; min-width: 2px; }
.mlg { list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 4px 20px; font-size: 13px; color: var(--muted); }
.mlg li { display: flex; align-items: center; gap: 6px; }
.mlg b { color: var(--ink); font-weight: 600; }
.sw { width: 10px; height: 10px; border-radius: 3px; }
/* 由准到粗：深 → 浅，"无域名"用中性灰 */
.proxy { background: var(--brand); }
.conn { background: var(--g-social); }
.pair { background: color-mix(in srgb, var(--g-social) 62%, var(--panel)); }
.ip { background: color-mix(in srgb, var(--g-social) 32%, var(--panel)); }
.none { background: var(--line-strong); }
.form { display: flex; flex-direction: column; gap: 8px; }
.form label { font-size: 13px; color: var(--muted); margin-top: 4px; }
.guide { margin: 0 0 10px; }
.ipin { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; max-width: 320px; }
</style>
