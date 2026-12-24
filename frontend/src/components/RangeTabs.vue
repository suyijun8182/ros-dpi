<template>
  <div class="seg">
    <button v-for="r in list" :key="r" :class="{ on: current === r }" :aria-pressed="current === r" @click="ui.range = r">{{ t('range.' + r) }}</button>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RANGES, ui } from '../state.js'

// fallback：全局选的范围不在 list 里时，页面实际用的是哪一个
const props = defineProps({ list: { type: Array, default: () => RANGES }, fallback: { type: String, default: '' } })
const current = computed(() => (props.list.includes(ui.range) ? ui.range : props.fallback))
const { t } = useI18n()
</script>
