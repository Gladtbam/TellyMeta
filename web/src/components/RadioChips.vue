<script setup lang="ts" generic="T extends string">
import { useId } from 'vue'

/** 页面内的单选筛选条，选项较多时可横向滚动。 */
defineProps<{ label: string; options: { value: T; label: string }[] }>()
const model = defineModel<T>({ required: true })
const name = useId()
</script>

<template>
  <fieldset class="radios">
    <legend class="sr-only">{{ label }}</legend>
    <label v-for="option in options" :key="option.value" class="radios__item">
      <input v-model="model" class="sr-only" type="radio" :name="name" :value="option.value" />
      <span>{{ option.label }}</span>
    </label>
  </fieldset>
</template>

<style scoped>
.radios {
  display: flex;
  gap: 8px;
  min-width: 0;
  margin: 12px 0 0;
  padding: 0;
  overflow-x: auto;
  border: 0;
  scrollbar-width: none;
}

.radios::-webkit-scrollbar {
  display: none;
}

.radios__item {
  position: relative;
  flex: none;
  cursor: pointer;
}

.radios__item span {
  display: block;
  padding: 8px 14px;
  border-radius: 999px;
  background: var(--surface);
  font-size: 0.875rem;
}

.radios__item input:checked + span {
  background: var(--accent);
  color: var(--on-accent);
}

.radios__item input:focus-visible + span {
  outline: 2px solid var(--link);
  outline-offset: -2px;
}
</style>
