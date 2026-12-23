<script setup lang="ts">
import { LockKeyhole } from '@lucide/vue'
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { call } from '@/api/client'
import type { InboxItem, NotificationPreferences } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import OpsLogList from '@/components/OpsLogList.vue'
import SegmentedTabs from '@/components/SegmentedTabs.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { useAction } from '@/lib/action'
import { formatDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'
import { findAccount, me } from '@/stores/me'

type Tab = 'inbox' | 'preferences' | 'alerts'
const tab = ref<Tab>('inbox')

const { data, error, loading, load } = createResource(() => call('get', '/api/miniapp/notifications'))
void load()
if (!me.data.value) void me.load()

const tabs = computed(() => {
  const list: { id: Tab; label: string }[] = [
    { id: 'inbox', label: '收件箱' },
    { id: 'preferences', label: '提醒偏好' },
  ]
  if (data.value?.is_admin) list.push({ id: 'alerts', label: '运维告警' })
  return list
})

const SEVERITY = {
  critical: { label: '严重', tone: 'danger' },
  warning: { label: '警告', tone: 'warn' },
  info: { label: '通知', tone: 'info' },
} as const
const severityOf = (item: InboxItem) =>
  SEVERITY[item.severity as keyof typeof SEVERITY] ?? SEVERITY.info

/** 通知对应的站内页面；仅接受本应用内的地址。 */
function linkOf(item: InboxItem): { to: string; label: string } | null {
  const url = item.action_url?.trim() ?? ''
  if (url.includes('tab=requests')) return { to: '/requests', label: '查看求片' }
  if (url.includes('tab=issues')) return { to: '/issues', label: '查看报错' }
  if (item.server_id && findAccount(item.server_id)) {
    return { to: `/account/${item.server_id}`, label: '查看账号' }
  }
  const page = /^(?:\/webapp\/)?((?:account|miniapp)\.html(?:\?[^#]*)?)(?:#.*)?$/.exec(url)?.[1]
  return page ? { to: `/${page}`, label: '前往个人中心' } : null
}

const { busy, run } = useAction()
const markRead = (item?: InboxItem) =>
  run(item ? String(item.id) : 'all', async () => {
    const result = await call('post', '/api/miniapp/notifications/read', {
      body: item ? { item_id: item.id, mark_all: false } : { mark_all: true },
    })
    if (!data.value) return
    for (const entry of data.value.items) {
      if (!item || entry.id === item.id) entry.is_read = true
    }
    data.value.unread_count = result.unread_count
    if (me.data.value) {
      me.data.value.unread_notification_count = result.unread_count
      me.data.value.has_unread_mandatory_notification = result.has_unread_mandatory
    }
  })

/** 未启用的体系不展示对应提醒。 */
const preferenceItems = computed(() => {
  const user = me.data.value
  const accounts = user?.media_accounts ?? []
  const watchTime = !user || user.enable_watch_time || accounts.some((a) => a.enable_watch_time)
  const traffic = !user || user.enable_traffic || accounts.some((a) => a.enable_traffic)
  const list: { key: keyof NotificationPreferences; title: string; subtitle: string; shown: boolean }[] = [
    {
      key: 'allow_pre_expiry_reminder',
      title: '到期提醒',
      subtitle: '媒体账号即将到期时提醒续期',
      shown: true,
    },
    {
      key: 'allow_watch_time_milestone',
      title: '观看达标',
      subtitle:
        !user || user.enable_points
          ? '本周期观看度达到免积分续期门槛时提醒'
          : '本周期播放时长达到续期门槛时提醒',
      shown: watchTime,
    },
    {
      key: 'allow_traffic_80_alert',
      title: '流量预警',
      subtitle: '本周期流量用到 80% 时提醒',
      shown: traffic,
    },
    {
      key: 'allow_cycle_reset',
      title: '周期重置',
      subtitle: '每月流量配额重置后通知',
      shown: traffic,
    },
    {
      key: 'allow_self_action_receipt',
      title: '操作回执',
      subtitle: '在小程序中完成操作后，私聊发送一份记录',
      shown: true,
    },
  ]
  return list.filter((item) => item.shown)
})

async function savePreference(key: keyof NotificationPreferences, value: boolean) {
  const saved = await call('put', '/api/miniapp/notifications/preferences', { body: { [key]: value } })
  if (data.value) data.value.preferences = saved
}
</script>

<template>
  <main class="page">
    <h1 class="page__title">通知中心</h1>
    <SegmentedTabs v-model="tab" label="通知中心" :tabs="tabs" />

    <div v-if="!data" class="section">
      <StateView :loading="loading" :error="error" @retry="load" />
    </div>

    <AppSection
      v-else-if="tab === 'inbox'"
      :title="data.unread_count ? `${data.unread_count} 条未读` : '全部已读'"
      footer="这里只保留近 30 天内未能私聊送达的通知。若经常出现，请检查是否停用了机器人。"
    >
      <template v-if="data.unread_count" #action>
        <button type="button" class="text-button" :disabled="busy !== null" @click="markRead()">全部标为已读</button>
      </template>
      <StateView v-if="!data.items.length" empty="没有未送达的通知" />
      <article v-for="item in data.items" :key="item.id" class="item" :class="{ 'is-unread': !item.is_read }">
        <header class="item__head">
          <h3 class="item__title">{{ item.title }}</h3>
          <StatusBadge :tone="severityOf(item).tone">
            {{ item.is_mandatory ? `重要 · ${severityOf(item).label}` : severityOf(item).label }}
          </StatusBadge>
        </header>
        <p class="item__body prewrap">{{ item.body_text }}</p>
        <p class="item__meta">{{ [formatDateTime(item.created_at), item.server_name].filter(Boolean).join(' · ') }}</p>
        <p v-if="item.delivery_error" class="item__meta">未送达原因：{{ item.delivery_error }}</p>
        <div v-if="linkOf(item) || !item.is_read" class="item__actions">
          <RouterLink v-if="linkOf(item)" class="text-button" :to="linkOf(item)!.to">{{ linkOf(item)!.label }}</RouterLink>
          <button
            v-if="!item.is_read"
            type="button"
            class="text-button"
            :disabled="busy !== null"
            @click="markRead(item)"
          >
            标为已读
          </button>
        </div>
      </article>
    </AppSection>

    <template v-else-if="tab === 'preferences'">
      <AppSection>
        <SwitchCell
          v-for="item in preferenceItems"
          :key="item.key"
          :model-value="data.preferences[item.key]"
          :title="item.title"
          :subtitle="item.subtitle"
          :save="(next) => savePreference(item.key, next)"
        />
        <template #footer>
          <LockKeyhole class="lock" :size="13" aria-hidden="true" />
          过期封禁、删号预警、超流停用、求片结果和安全相关的通知始终发送，无法关闭。
        </template>
      </AppSection>
    </template>

    <OpsLogList v-else />
  </main>
</template>

<style scoped>
.item {
  position: relative;
  padding: 12px var(--cell-x);
}

.item.is-unread::before {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  left: 0;
  width: 3px;
  background: var(--accent);
}

.item__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.item__title {
  font-weight: 600;
}

.item__body {
  margin-top: 6px;
  font-size: 0.9375rem;
}

.item__meta {
  margin-top: 6px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.item__actions {
  display: flex;
  align-items: center;
  gap: 20px;
  margin-top: 6px;
}

a.text-button {
  display: inline-flex;
  align-items: center;
}

.lock {
  vertical-align: -2px;
}
</style>
