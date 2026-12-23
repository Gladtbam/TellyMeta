<script setup lang="ts">
import { ref } from 'vue'
import type { RouteItem } from '@/lib/routes'
import AppCell from './AppCell.vue'
import RouteSheet from './RouteSheet.vue'
import StatusBadge from './StatusBadge.vue'

defineProps<{ items: RouteItem[] }>()

const selected = ref<RouteItem | null>(null)
const open = ref(false)
function edit(item: RouteItem) {
  selected.value = item
  open.value = true
}
</script>

<template>
  <AppCell
    v-for="item in items"
    :key="item.category"
    action
    :title="item.label"
    :subtitle="item.description"
    @click="edit(item)"
  >
    <template #value>
      <StatusBadge :tone="item.status.tone">{{ item.status.text }}</StatusBadge>
    </template>
  </AppCell>
  <RouteSheet v-model="open" :item="selected" />
</template>
