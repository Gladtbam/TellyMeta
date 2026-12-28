<script setup lang="ts">
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import type { ServerForm } from './form'

/** 固定积分或续期价格的比例，两种计价方式均以 0 表示免费。 */
defineProps<{ label: string }>()
const mode = defineModel<ServerForm['request_points_mode']>('mode', { required: true })
const fixed = defineModel<number | null>('fixed', { required: true })
const ratio = defineModel<number | null>('ratio', { required: true })
</script>

<template>
  <SelectField
    v-model="mode"
    label="计价方式"
    :options="[
      { value: 'fixed', label: '固定积分' },
      { value: 'ratio', label: '续期价格的比例' },
    ]"
  />
  <NumberField v-if="mode === 'fixed'" v-model="fixed" :label="label" note="0 表示免费" unit="积分" :min="0" />
  <NumberField
    v-else
    v-model="ratio"
    label="价格比例"
    note="0.1 表示续期价格的 10%，0 表示免费"
    :min="0"
    step="any"
  />
</template>
