<template>
  <Teleport to="body">
    <div v-if="open" class="ov" @click.self="dismissible && $emit('close')">
      <div ref="box" class="box" tabindex="-1" role="dialog" aria-modal="true" :aria-label="title" :style="{ maxWidth: width }">
        <div class="hd"><h2>{{ title }}</h2><span class="sp" /><slot name="tools" />
          <button class="btn ghost x" @click="$emit('close')" :aria-label="t('common.close')"><Icon name="close" /></button></div>
        <div class="bd"><slot /></div>
      </div>
    </div>
  </Teleport>
</template>

<script>
const stack = []   // 打开着的弹窗，后开的在上面；按键只归最上面那个
</script>

<script setup>
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import Icon from './Icon.vue'

// dismissible=false：按 Esc、点遮罩不关，只能点按钮（例如只显示一次的令牌）
const props = defineProps({ open: Boolean, title: String, width: { type: String, default: '760px' }, dismissible: { type: Boolean, default: true } })
const emit = defineEmits(['close'])
const { t } = useI18n()
const box = ref(null)
const me = {}
let back = null   // 打开前的焦点，关闭后还回去

function onKey(e) {
  if (stack[stack.length - 1] !== me || !box.value) return
  if (e.key === 'Escape' && !e.isComposing && !e.defaultPrevented) {   // 输入法选字时的 Esc 不算
    if (props.dismissible) emit('close')
  } else if (e.key === 'Tab') {   // Tab 只在弹窗里循环，不跑到后面的页面
    const els = [...box.value.querySelectorAll('a[href], button, input, select, textarea, [tabindex="0"]')].filter(x => !x.disabled && x.offsetParent)
    const at = document.activeElement
    const first = els[0], last = els[els.length - 1]
    if (!first) e.preventDefault()
    else if (!box.value.contains(at) || (e.shiftKey ? at === first || at === box.value : at === last)) { e.preventDefault(); (e.shiftKey ? last : first).focus() }
  }
}
function release() {
  const i = stack.indexOf(me)
  if (i < 0) return
  stack.splice(i, 1)
  document.removeEventListener('keydown', onKey)
  if (back && back.isConnected) back.focus({ preventScroll: true })
  back = null
}
watch(() => props.open, async open => {
  if (!open) return release()
  back = document.activeElement
  stack.push(me)
  document.addEventListener('keydown', onKey)
  await nextTick()
  if (box.value && !box.value.contains(document.activeElement)) box.value.focus({ preventScroll: true })
}, { immediate: true })
onBeforeUnmount(release)
</script>

<style scoped>
.ov { position: fixed; inset: 0; background: rgba(12, 18, 28, .42); z-index: 100; display: grid; place-items: center; padding: 16px; }
.box { width: 100%; max-height: calc(100vh - 32px); overflow: auto; background: var(--panel); border-radius: 16px; outline: none; box-shadow: 0 20px 60px rgba(0, 0, 0, .25); }
.hd { display: flex; align-items: center; gap: 10px; padding: 16px 16px 6px 22px; position: sticky; top: 0; background: var(--panel); z-index: 1; }
.hd h2 { margin: 0; font: 600 17px/1.3 var(--sans); }
.sp { flex: 1; }
.x { width: 34px; padding: 0; }
.bd { padding: 6px 22px 22px; }
</style>
