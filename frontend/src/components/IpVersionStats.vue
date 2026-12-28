<template>
  <div class="versions">
    <template v-for="v in ['v4', 'v6']" :key="v">
      <span class="muted">IP{{ v }}</span>
      <span class="num down">↓ {{ bytes(ipver[v].down) }}</span>
      <span class="num up">↑ {{ bytes(ipver[v].up) }}</span>
    </template>
  </div>
</template>

<script setup>
import { bytes } from '../format.js'

defineProps({ ipver: { type: Object, required: true } })
</script>

<style scoped>
.versions {
  display: grid; grid-template-columns: auto repeat(2, minmax(0, 1fr)); gap: 3px 8px;
  max-width: 340px; min-width: 0; font-size: 13px; border-top: 1px solid var(--line); padding-top: 6px;
}
.num { text-align: right; overflow-wrap: anywhere; }
</style>
