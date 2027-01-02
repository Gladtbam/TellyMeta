<script setup lang="ts">
const props = defineProps<{
  values: number[]
  unit?: string
  /** 缺省时显示带正负号的数字。 */
  format?: (value: number) => string
}>()
const model = defineModel<number | null>({ required: true })
const text = (value: number) => props.format?.(value) ?? (value > 0 ? `+${value}` : String(value))
</script>

<template>
  <div class="quick" role="group" aria-label="常用数值">
    <button
      v-for="value in values"
      :key="value"
      type="button"
      class="quick__item"
      :aria-pressed="model === value"
      @click="model = value"
    >
      {{ text(value) }}<template v-if="unit"> {{ unit }}</template>
    </button>
  </div>
</template>

<style scoped>
.quick {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px var(--cell-x) 14px;
}

.quick__item {
  min-height: 38px;
  padding: 6px 14px;
  border-radius: 999px;
  background: var(--fill);
  font-size: 0.9375rem;
  font-variant-numeric: tabular-nums;
}

.quick__item[aria-pressed='true'] {
  background: var(--accent);
  color: var(--on-accent);
}
</style>
