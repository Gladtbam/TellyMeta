<script setup lang="ts">
import { computed, onScopeDispose, watch } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import MeterCell from '@/components/MeterCell.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showDialog } from '@/lib/feedback'
import { settings } from '@/stores/settings'

const POLL_INTERVAL = 5000

const { data: lock, error, loading, load } = settings.securityLock
void load()

// 仍有账号等待媒体服务器执行停用时持续刷新
let timer = 0
watch(lock, (next) => {
  window.clearTimeout(timer)
  if (next?.pending) timer = window.setTimeout(load, POLL_INTERVAL)
})
onScopeDispose(() => window.clearTimeout(timer))

const percent = computed(() => (lock.value?.total ? (lock.value.locked / lock.value.total) * 100 : 0))

const { busy, run } = useAction()
const lockAll = () =>
  run('lock', async () => {
    const confirmed = await confirmDialog({
      title: '停用全部媒体账号？',
      message:
        '• 所有用户会立即掉线，并收到通知\n• 每个用户须自行重置密码才能恢复，无法一键撤销\n• 已绑定的服务器管理员账号会被更换密码，您也需要重置后才能登录',
      confirmText: '继续',
      danger: true,
    })
    if (!confirmed) return
    const finallyConfirmed = await confirmDialog({
      title: '最后确认',
      message: `立即停用全部 ${lock.value?.total ?? ''} 个媒体账号？`,
      confirmText: '立即停用',
      danger: true,
    })
    if (!finallyConfirmed) return
    const result = await call('post', '/api/settings/security_lock')
    void load()
    void showDialog(
      `${result.message}\n\n媒体服务器的 API Key 也可能已泄露，请重新生成，并在服务器设置中更新。`,
    )
  })
</script>

<template>
  <AppSection>
    <StateView v-if="!lock" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <MeterCell
        title="已锁定账号"
        :value="`${lock.locked} / ${lock.total}`"
        :percent="percent"
        :tone="lock.locked ? 'danger' : undefined"
        :note="lock.locked ? '用户重置密码后自动解除锁定。' : '当前没有锁定的账号。'"
      />
      <AppCell
        v-if="lock.pending"
        title="等待媒体服务器执行"
        subtitle="服务器离线时会自动重试"
        :value="`${lock.pending} 个`"
      />
    </template>
  </AppSection>

  <AppSection footer="怀疑媒体服务器被入侵或数据库泄露时使用。没有绑定 Telegram 的账号不受影响，需要到媒体服务器手动处理。">
    <AppCell
      action
      tone="danger"
      title="停用全部媒体账号"
      :busy="busy !== null"
      :disabled="!lock"
      @click="lockAll"
    />
  </AppSection>
</template>
