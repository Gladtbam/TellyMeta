<script setup lang="ts">
import { ref } from 'vue'
import ExpandCell from '@/components/ExpandCell.vue'

/** 一种小游戏的开关与设置，设置默认收起。 */
defineProps<{ title: string; note?: string }>()
const enabled = defineModel<boolean>({ required: true })
const expanded = ref(false)
</script>

<template>
  <ExpandCell v-model="expanded" :title="title" :subtitle="enabled ? note : '已关闭'" :disabled="!enabled">
    <template #trailing>
      <input v-model="enabled" class="switch" type="checkbox" role="switch" :aria-label="title" />
    </template>
    <slot />
  </ExpandCell>
</template>
