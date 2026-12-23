<script setup lang="ts">
import { type SystemSwitchKey, toggleSystemSwitch, useSystem } from '@/stores/settings'
import SwitchCell from './SwitchCell.vue'

defineProps<{ setting: SystemSwitchKey; title: string; subtitle?: string; disabled?: boolean }>()
const system = useSystem()
</script>

<template>
  <SwitchCell
    :model-value="!disabled && system[setting]"
    :title="title"
    :subtitle="subtitle"
    :disabled="disabled"
    :save="() => toggleSystemSwitch(setting)"
  />
</template>
