<script setup lang="ts">
import { formatClock } from '@/lib/format'

/** 小游戏页面顶部的标题、倒计时、数据与提示。 */
defineProps<{
  title: string
  remaining: number
  active: boolean
  stats: [label: string, value: string | number][]
  banner: { ok: boolean; text: string } | null
}>()
</script>

<template>
  <header class="head">
    <h1 class="page__title">{{ title }}</h1>
    <slot name="badge" />
  </header>
  <dl class="meta" :style="{ gridTemplateColumns: `repeat(${stats.length + 1}, 1fr)` }">
    <div><dt>剩余</dt><dd :class="{ 'is-urgent': active && remaining <= 60 }">{{ formatClock(remaining) }}</dd></div>
    <div v-for="[label, value] in stats" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div>
  </dl>
  <p v-if="banner" class="banner" :class="{ 'is-ok': banner.ok }" role="status">{{ banner.text }}</p>
</template>

<style scoped>
.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-right: var(--cell-x);
}

.meta {
  display: grid;
  gap: 8px;
  margin: 14px 0 12px;
  padding: 0 var(--cell-x);
}

.meta dt {
  color: var(--muted);
  font-size: 0.8125rem;
}

.meta dd {
  margin: 0;
  font-size: 1.0625rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.meta .is-urgent {
  color: var(--danger);
}

.banner {
  margin-bottom: 12px;
  padding: 12px var(--cell-x);
  border-left: 4px solid var(--warn);
  border-radius: 8px;
  background: var(--surface);
  font-size: 0.9375rem;
}

.banner.is-ok {
  border-color: var(--ok);
}
</style>
