<script setup lang="ts">
import { MonitorPlay, MonitorSmartphone } from '@lucide/vue'
import { RouterLink } from 'vue-router'
import { call } from '@/api/client'
import type { MediaDevice } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { formatDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'

const props = defineProps<{ serverId: number }>()
const path = { server_id: props.serverId }

const { data: devices, error, loading, load } = createResource(() =>
  call('get', '/api/miniapp/accounts/{server_id}/devices', { path }),
)
void load()

const nameOf = (device: MediaDevice) => device.device_name || device.client || '未知设备'

const { busy, run } = useAction()
const signOut = (device: MediaDevice) =>
  run(device.session_id, async () => {
    const confirmed = await confirmDialog({
      title: `让「${nameOf(device)}」退出登录？`,
      message: '正在播放的影片会停止，再次使用需要重新输入密码。这台设备上登录的其他账号也可能一起退出。',
      confirmText: '退出登录',
      danger: true,
    })
    if (!confirmed) return
    try {
      const result = await call('delete', '/api/miniapp/accounts/{server_id}/devices/{session_id}', {
        path: { ...path, session_id: device.session_id },
      })
      showResult(result.message, '已退出登录')
    } finally {
      void load()
    }
  })
</script>

<template>
  <main class="page">
    <h1 class="page__title">登录设备</h1>
    <p class="page__lead">最近使用您账号的设备。发现陌生设备时，先让它退出登录，再重置密码。</p>

    <AppSection footer="长时间没有使用的设备不会显示。重置密码可以让全部设备退出登录。">
      <template #action>
        <button type="button" class="text-button" :disabled="loading" @click="load">刷新</button>
      </template>
      <StateView
        v-if="!devices?.length || error"
        :loading="loading"
        :error="error"
        empty="最近没有设备在使用这个账号"
        @retry="load"
      />
      <article v-for="device in error ? [] : devices" :key="device.session_id" class="device">
        <component
          :is="device.now_playing ? MonitorPlay : MonitorSmartphone"
          class="device__icon"
          :size="22"
          :stroke-width="1.75"
          aria-hidden="true"
        />
        <div class="device__body">
          <h3 class="device__name">{{ nameOf(device) }}</h3>
          <p v-if="device.now_playing" class="device__playing">
            {{ device.is_paused ? '已暂停' : '正在播放' }}：{{ device.now_playing }}
          </p>
          <p class="device__meta">{{ [device.client, device.ip].filter(Boolean).join(' · ') }}</p>
          <p v-if="device.last_active_at" class="device__meta">
            最近活动 {{ formatDateTime(device.last_active_at) }}
          </p>
          <div class="device__actions">
            <button
              type="button"
              class="text-button device__sign-out"
              :disabled="busy !== null"
              @click="signOut(device)"
            >
              {{ busy === device.session_id ? '正在处理…' : '退出登录' }}
            </button>
            <RouterLink
              v-if="device.now_playing"
              class="text-button"
              :to="{ path: '/issues', query: { server: serverId, title: device.now_playing } }"
            >
              片源有问题？
            </RouterLink>
          </div>
        </div>
      </article>
    </AppSection>
  </main>
</template>

<style scoped>
.device {
  display: flex;
  gap: 12px;
  padding: 12px var(--cell-x);
}

.device__icon {
  flex: none;
  margin-top: 1px;
  color: var(--link);
}

.device__body {
  flex: 1;
  min-width: 0;
}

.device__name {
  font-weight: 600;
}

.device__playing {
  margin-top: 4px;
  font-size: 0.875rem;
}

.device__meta {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.device__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0 20px;
  margin-top: 4px;
}

.device__actions a {
  display: inline-flex;
  align-items: center;
}

.device__sign-out {
  color: var(--danger);
}
</style>
