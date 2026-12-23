<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed } from 'vue'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import RouteList from '@/components/RouteList.vue'
import StateView from '@/components/StateView.vue'
import { globalRouteItems } from '@/lib/routes'
import { settings } from '@/stores/settings'

const { data, error, loading, load } = settings.routes
void load()

const items = computed(() => (data.value ? globalRouteItems(data.value) : []))
</script>

<template>
  <AppSection v-if="data && !data.telegram_chat_id_configured">
    <p class="notice notice--warn">
      <TriangleAlert :size="20" aria-hidden="true" />
      还没有配置主群 ID，发送到「主群」以及没有填写群组 ID 的话题通知都无法送达。
    </p>
  </AppSection>

  <AppSection title="全局通知">
    <StateView v-if="!data" :loading="loading" :error="error" @retry="load" />
    <RouteList v-else :items="items" />
  </AppSection>

  <AppSection title="各服务器的通知" footer="媒体入库、求片审核和单台服务器的故障通知默认不发送，需要在对应服务器的「通知」里开启。">
    <AppCell
      v-for="server in settings.servers.data.value"
      :key="server.id"
      :to="{ path: `/settings/servers/${server.id}`, query: { tab: 'notify' } }"
      :title="server.name"
    />
  </AppSection>
</template>
