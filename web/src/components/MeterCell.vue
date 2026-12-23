<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{
  title: string
  value: string
  percent: number
  note?: string
  tone?: 'ok' | 'warn' | 'danger'
}>()
const width = computed(() => `${Math.max(0, Math.min(100, props.percent))}%`)
</script>

<template>
  <div class="meter">
    <div class="meter__head">
      <span>{{ title }}</span>
      <span class="meter__value">{{ value }}</span>
    </div>
    <div
      class="meter__track"
      role="meter"
      :aria-label="title"
      aria-valuemin="0"
      aria-valuemax="100"
      :aria-valuenow="Math.round(percent)"
      :aria-valuetext="value"
    >
      <div class="meter__fill" :class="tone && `is-${tone}`" :style="{ width }" />
    </div>
    <p v-if="note" class="meter__note">{{ note }}</p>
  </div>
</template>

<style scoped>
.meter {
  padding: 12px var(--cell-x) 14px;
}

.meter__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 2px 12px;
}

.meter__value {
  color: var(--muted);
  font-size: 0.9375rem;
  font-variant-numeric: tabular-nums;
}

.meter__track {
  height: 6px;
  margin-top: 10px;
  overflow: hidden;
  border-radius: 3px;
  background: var(--fill);
}

.meter__fill {
  height: 100%;
  min-width: 0;
  border-radius: 3px;
  background: var(--accent);
  transition: width 0.3s;
}

.meter__fill.is-ok {
  background: var(--ok);
}

.meter__fill.is-warn {
  background: var(--warn);
}

.meter__fill.is-danger {
  background: var(--danger);
}

.meter__note {
  margin-top: 8px;
  color: var(--muted);
  font-size: 0.8125rem;
}
</style>
