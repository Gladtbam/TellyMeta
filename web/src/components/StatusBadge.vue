<script setup lang="ts">
import type { Tone } from '@/lib/account'

defineProps<{ tone: Tone }>()
</script>

<template>
  <span class="badge" :class="`badge--${tone}`"><slot /></span>
</template>

<style scoped>
/* 文字保持正文颜色以保证对比度，状态色只用于圆点 */
.badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--fill);
  color: var(--text);
  font-size: 0.8125rem;
  font-weight: 500;
  white-space: nowrap;
}

.badge::before {
  content: '';
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--muted);
}

.badge--ok::before {
  background: var(--ok);
}

.badge--warn::before {
  background: var(--warn);
}

.badge--danger::before {
  background: var(--danger);
}

.badge--info::before {
  background: var(--link);
}
</style>
