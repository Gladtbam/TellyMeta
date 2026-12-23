<script setup lang="ts">
import { computed } from 'vue'
import type { ServerConfig } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import RouteList from '@/components/RouteList.vue'
import StateView from '@/components/StateView.vue'
import { serverRouteItems } from '@/lib/routes'
import { settings } from '@/stores/settings'

const props = defineProps<{ server: ServerConfig }>()
const { data, error, loading, load } = settings.routes
void load()
const items = computed(() => (data.value ? serverRouteItems(data.value, props.server) : []))
</script>

<template>
  <AppSection footer="这里的修改会立即生效。">
    <StateView v-if="!data" :loading="loading" :error="error" @retry="load" />
    <RouteList v-else :items="items" />
  </AppSection>
</template>
