<script setup lang="ts">
import { computed, useId } from 'vue'
import { useFieldError } from '@/lib/fieldError'

defineProps<{ label: string }>()
const day = defineModel<string>('day', { required: true })
const time = defineModel<string>('time', { required: true })

const id = useId()
const { error, onInvalid, clearError } = useFieldError()

/** 将常见的 cron 日期写法转换为文字，便于核对。 */
const summary = computed(() => {
  const value = day.value.trim()
  if (value === '*') return '每天执行'
  const step = /^\*\/(\d+)$/.exec(value)?.[1]
  if (step) return `每 ${step} 天执行`
  const days = value.split(',')
  if (days.every((d) => /^\d+$/.test(d) && Number(d) >= 1 && Number(d) <= 31)) return `每月 ${days.join('、')} 日执行`
  return value ? `按 ${value} 执行` : ''
})
</script>

<template>
  <div class="field field--inline" role="group" :aria-labelledby="id">
    <span :id="id" class="field__label">
      {{ label }}<span class="summary">{{ summary }}</span>
    </span>
    <span class="field__control">
      <input
        v-model="day"
        class="input day"
        :class="{ 'is-invalid': error }"
        aria-label="日期"
        autocapitalize="off"
        autocomplete="off"
        required
        @input="clearError"
        @invalid="onInvalid"
      />
      <input v-model="time" class="input time" type="time" aria-label="时间" required @input="clearError" @invalid="onInvalid" />
    </span>
    <p v-if="error" class="field__error">{{ error }}</p>
  </div>
</template>

<style scoped>
.summary {
  display: block;
  color: var(--muted);
  font-size: 0.8125rem;
}

.input {
  padding-inline: 8px;
  text-align: center;
}

.day {
  width: 3.25rem;
}

.time {
  width: 7.375rem;
}
</style>
