<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { watch } from 'vue'
import { call } from '@/api/client'
import type { GamesConfig } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import { createResource } from '@/lib/resource'
import { useSystem } from '@/stores/settings'
import GamesForm from './GamesForm.vue'

const system = useSystem()
const { data, error, loading, load } = createResource(() => call('get', '/api/settings/system/games'))

// 可用状态受总开关、积分和流量开关影响，系统配置刷新后重新读取
watch(system, load, { immediate: true })

const submit = async (body: GamesConfig) => {
  const result = await call('post', '/api/settings/system/games', { body })
  void load()
  return result.message
}
</script>

<template>
  <AppSection footer="群里聊天达到一定条数后，随机掉落宝箱或小游戏，参与者可以赢取奖励。">
    <SystemSwitch setting="enable_chat_drop_games" title="聊天掉落与小游戏" />
    <p
      v-if="system.enable_chat_drop_games && data && !data.status.effective_available && data.status.unavailable_reason"
      class="notice notice--warn"
    >
      <TriangleAlert :size="20" aria-hidden="true" />{{ data.status.unavailable_reason }}
    </p>
  </AppSection>
  <template v-if="system.enable_chat_drop_games">
    <AppSection v-if="!data"><StateView :loading="loading" :error="error" @retry="load" /></AppSection>
    <GamesForm v-else class="section" :config="data" :submit="submit" />
  </template>
</template>
