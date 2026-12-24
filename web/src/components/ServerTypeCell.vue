<script setup lang="ts">
import { computed } from 'vue'
import { mediaServerType, playerHint, SERVER_TYPE_LABELS } from '@/lib/server'
import AppCell from './AppCell.vue'
import ServerLogo from './ServerLogo.vue'

/** 说明这是哪种服务器，以及在播放器中该选哪一种；放在地址上方。 */
const props = defineProps<{ type: string }>()
const type = computed(() => mediaServerType(props.type))
</script>

<template>
  <AppCell v-if="type" :subtitle="playerHint(type)">
    <template #icon><ServerLogo :type="type" :size="44" /></template>
    <strong class="name">{{ SERVER_TYPE_LABELS[type] }} 服务器</strong>
  </AppCell>
</template>

<style scoped>
.name {
  font-size: 1.0625rem;
  font-weight: 650;
}
</style>
