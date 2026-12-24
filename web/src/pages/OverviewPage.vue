<script setup lang="ts">
import { UserSearch } from '@lucide/vue'
import { computed } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import ServerLogo from '@/components/ServerLogo.vue'
import StatGrid from '@/components/StatGrid.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { formatBytes, formatDateTime, formatShortDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'
import { SERVER_TYPE_LABELS } from '@/lib/server'

const { data, error, loading, load } = createResource(() => call('get', '/api/miniapp/admin/overview'))
void load()

const stats = computed(() => {
  if (!data.value) return []
  const { accounts, expiring_count } = data.value
  return [
    { label: '正常账号', value: accounts.active },
    { label: '7 天内到期', value: expiring_count },
    { label: '已过期', value: accounts.expired },
    { label: '超流停用', value: accounts.traffic_suspended },
    { label: '安全锁定', value: accounts.security_locked },
    { label: '管理员停用', value: accounts.admin_suspended },
    { label: '账号总数', value: accounts.total },
  ]
})
const moreText = (total: number, shown: number) =>
  total > shown ? `共 ${total} 条，这里显示最早的 ${shown} 条。` : undefined
</script>

<template>
  <main class="page">
    <h1 class="page__title">运营概览</h1>
    <StateView v-if="!data" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <AppSection title="媒体账号">
        <StatGrid :stats="stats" />
        <AppCell to="/users" :icon="UserSearch" title="查找用户" />
      </AppSection>

      <AppSection title="媒体服务器" footer="流量为各账号本周期用量的合计，每个账号的周期起点不同。">
        <StateView v-if="!data.servers.length" empty="没有启用的媒体服务器" />
        <AppCell
          v-for="server in data.servers"
          :key="server.id"
          :to="`/settings/servers/${server.id}`"
          :title="server.name"
        >
          <template #icon><ServerLogo :type="server.server_type" /></template>
          <template #subtitle>
            <strong>{{ SERVER_TYPE_LABELS[server.server_type] }}</strong> · {{ server.account_count }} 个账号<br />
            本周期流量 {{ formatBytes(server.cycle_traffic_bytes) }}
          </template>
          <template #value>
            <StatusBadge :tone="server.is_online ? 'ok' : 'danger'">{{ server.is_online ? '在线' : '离线' }}</StatusBadge>
          </template>
        </AppCell>
      </AppSection>

      <AppSection
        title="待审核求片"
        :footer="
          moreText(data.pending_request_count, data.pending_requests.length) ??
          (data.pending_requests.length ? '请在 Telegram 的求片卡片上审核。' : undefined)
        "
      >
        <StateView v-if="!data.pending_requests.length" empty="没有待审核的求片" />
        <AppCell
          v-for="request in data.pending_requests"
          :key="request.id"
          :title="request.title"
          :subtitle="`#${request.id} · ${request.library_name} · ${formatDateTime(request.created_at)}`"
          :value="request.wanted_count > 1 ? `${request.wanted_count} 人想看` : undefined"
        />
      </AppSection>

      <AppSection title="片源报错">
        <AppCell
          to="/settings/issues"
          title="待处理的问题"
          :value="data.open_issue_count ? `${data.open_issue_count} 个` : '没有'"
        />
      </AppSection>

      <AppSection title="7 天内到期" :footer="moreText(data.expiring_count, data.expiring.length)">
        <StateView v-if="!data.expiring.length" empty="最近 7 天没有账号到期" />
        <AppCell
          v-for="account in data.expiring"
          :key="`${account.server_name}-${account.user_id}`"
          :to="`/user/${account.user_id}`"
          :title="account.media_name"
          :subtitle="[account.server_name, account.auto_renew && '已开启自动续期'].filter(Boolean).join(' · ')"
          :value="formatShortDateTime(account.expires_at)"
        />
      </AppSection>
    </template>
  </main>
</template>
