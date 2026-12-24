<script setup lang="ts" generic="T extends string | number | null">
import { ChevronsUpDown } from '@lucide/vue'
import { useId } from 'vue'

defineProps<{
  label: string
  options: { value: T; label: string }[]
  note?: string
  disabled?: boolean
  /** 选项文字较长时让下拉框独占一行。 */
  stacked?: boolean
}>()
const model = defineModel<T>({ required: true })
const id = useId()
</script>

<template>
  <div class="field" :class="{ 'field--inline': !stacked }">
    <label class="field__label" :for="id">{{ label }}</label>
    <span class="field__control select">
      <select :id="id" v-model="model" class="input" :disabled="disabled">
        <option v-for="option in options" :key="String(option.value)" :value="option.value">
          {{ option.label }}
        </option>
      </select>
      <ChevronsUpDown class="select__icon" :size="16" aria-hidden="true" />
    </span>
    <p v-if="note || $slots.note" class="field__note"><slot name="note">{{ note }}</slot></p>
  </div>
</template>

<style scoped>
.select {
  position: relative;
  display: block;
}

.input {
  max-width: 100%;
  padding-right: 34px;
  text-overflow: ellipsis;
}

.input:disabled {
  opacity: 0.6;
}

.select__icon {
  position: absolute;
  top: calc(50% - 8px);
  right: 11px;
  color: var(--muted);
  pointer-events: none;
}
</style>
