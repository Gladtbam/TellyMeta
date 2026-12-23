<script setup lang="ts">
import { call } from '@/api/client'
import StateView from '@/components/StateView.vue'
import { createResource } from '@/lib/resource'
import ServerEditor from './ServerEditor.vue'

const props = defineProps<{ serverId: number | null }>()

const { data, error, loading, load } = createResource(async () =>
  props.serverId === null
    ? null
    : call('get', '/api/settings/servers/{server_id}', { path: { server_id: props.serverId } }),
)
if (props.serverId !== null) void load()
</script>

<template>
  <ServerEditor v-if="serverId === null || data" :server="data" @saved="load" />
  <StateView v-else :loading="loading" :error="error" @retry="load" />
</template>
