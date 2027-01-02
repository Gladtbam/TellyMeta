<script setup lang="ts">
import { call } from '@/api/client'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import { createResource } from '@/lib/resource'
import RiddlesForm from './RiddlesForm.vue'

const { data, error, loading, load } = createResource(() => call('get', '/api/settings/system/riddles'))
void load()
</script>

<template>
  <AppSection v-if="!data"><StateView :loading="loading" :error="error" @retry="load" /></AppSection>
  <RiddlesForm v-else :bank="data" />
</template>
