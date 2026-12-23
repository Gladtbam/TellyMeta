<script setup lang="ts">
defineProps<{
  cost: number
  /** 原价；高于现价时展示划线价与折扣标签。 */
  base?: number
  label?: string
}>()
</script>

<template>
  <span class="price">
    <template v-if="base !== undefined && base > cost">
      <span class="sr-only">原价</span><s>{{ base }}</s>
    </template>
    <span class="price__now">{{ cost }} 积分</span>
    <span v-if="base !== undefined && base > cost && label" class="price__label">{{ label }}</span>
  </span>
</template>

<style scoped>
.price {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: flex-end;
  gap: 2px 6px;
  font-variant-numeric: tabular-nums;
}

.price s {
  color: var(--muted);
  font-size: 0.875em;
}

.price__now {
  color: var(--text);
}

.price__label {
  padding: 1px 7px;
  border: 1px solid var(--danger);
  border-radius: 999px;
  color: var(--danger);
  font-size: 0.75rem;
}
</style>
