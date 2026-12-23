<script setup lang="ts">
import { call } from '@/api/client'
import type { MyRequest } from '@/api/types'
import type { Tone } from '@/lib/account'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { formatDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'
import AppSection from './AppSection.vue'
import StateView from './StateView.vue'
import StatusBadge from './StatusBadge.vue'

const STATUS: Record<string, { label: string; tone: Tone }> = {
  pending: { label: '待审核', tone: 'info' },
  processing: { label: '处理中', tone: 'info' },
  approved: { label: '已批准', tone: 'ok' },
  rejected: { label: '已拒绝', tone: 'danger' },
  canceled: { label: '已撤销', tone: 'neutral' },
  expired: { label: '超时自动取消', tone: 'neutral' },
  failed: { label: '添加失败', tone: 'danger' },
}

const ARRIVED: { label: string; tone: Tone } = { label: '已入库', tone: 'ok' }
const statusOf = (item: MyRequest) =>
  item.completed_at ? ARRIVED : (STATUS[item.status] ?? { label: item.status, tone: 'neutral' as const })
const canUnfollow = (item: MyRequest) =>
  item.is_follower && !item.completed_at && ['pending', 'processing', 'approved'].includes(item.status)

const { data, error, loading, load } = createResource(
  async () => (await call('get', '/api/miniapp/tools/requests')).items,
)
void load()

const { busy, run } = useAction()
const unfollow = (item: MyRequest) =>
  run(String(item.id), async () => {
    const result = await call('delete', '/api/miniapp/tools/requests/{request_id}/follow', {
      path: { request_id: item.id },
    })
    void load()
    showResult(result.message, '已取消登记')
  })
const cancel = (item: MyRequest) =>
  run(String(item.id), async () => {
    const confirmed = await confirmDialog({
      title: '撤销求片申请？',
      message: item.is_free ? undefined : '预留的积分会全部退还。',
      confirmText: '撤销申请',
      danger: true,
    })
    if (!confirmed) return
    const result = (await call('post', '/api/miniapp/tools/requests/{request_id}/cancel', {
      path: { request_id: item.id },
    })) as unknown as { message: string }
    void load()
    showResult(result.message, '已撤销')
  })
</script>

<template>
  <AppSection>
    <StateView v-if="!data?.length" :loading="loading" :error="error" empty="还没有求片记录" @retry="load" />
    <article v-for="item in data" :key="item.id" class="request">
      <header class="request__head">
        <h3 class="request__title">{{ item.title || `${item.media_type.toUpperCase()}:${item.media_id}` }}</h3>
        <StatusBadge :tone="statusOf(item).tone">{{ statusOf(item).label }}</StatusBadge>
      </header>
      <p class="request__meta">
        #{{ item.id }} · {{ item.library_name }} · {{ formatDateTime(item.created_at) }}
      </p>
      <p v-if="item.is_follower || item.wanted_count > 1" class="request__meta">
        {{ item.is_follower ? '我也想看 · ' : '' }}共 {{ item.wanted_count }} 人想看
      </p>
      <p v-if="!item.is_free && item.cost_label" class="request__meta">{{ item.cost_label }}</p>
      <p v-if="item.fail_reason" class="request__reason">{{ item.fail_reason }}</p>
      <button
        v-if="canUnfollow(item)"
        type="button"
        class="text-button request__cancel"
        :disabled="busy !== null"
        @click="unfollow(item)"
      >
        取消登记
      </button>
      <button
        v-else-if="item.status === 'pending' && !item.is_follower"
        type="button"
        class="text-button request__cancel"
        :disabled="busy !== null"
        @click="cancel(item)"
      >
        撤销申请
      </button>
    </article>
  </AppSection>
</template>

<style scoped>
.request {
  padding: 12px var(--cell-x);
}

.request__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.request__title {
  font-weight: 600;
}

.request__meta {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.request__reason {
  margin-top: 6px;
  font-size: 0.875rem;
}

.request__cancel {
  margin-top: 4px;
  color: var(--danger);
}
</style>
