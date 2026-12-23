<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import SecretField from '@/components/SecretField.vue'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({ tmdb_api_key: s.tmdb_api_key_masked, tvdb_api_key: s.tvdb_api_key_masked }),
  (form) =>
    call('post', '/api/settings/system/metadata', {
      body: { tmdb_api_key: form.tmdb_api_key.trim(), tvdb_api_key: form.tvdb_api_key.trim() },
    }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="用于补全剧集和电影信息，填写任意一个即可；两个都填写时优先使用 TMDB。重建 NFO 需要 TMDB。">
      <SecretField
        v-model="state.form.tmdb_api_key"
        label="TMDB API Key"
        :configured="Boolean(system.tmdb_api_key_masked)"
      />
      <SecretField
        v-model="state.form.tvdb_api_key"
        label="TVDB API Key"
        :configured="Boolean(system.tvdb_api_key_masked)"
      />
    </AppSection>
  </AppForm>
</template>
