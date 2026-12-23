<script setup lang="ts">
import { ref } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { formatDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'
import { scoreReasonLabel } from '@/lib/scores'

const props = defineProps<{ userId: number | null }>()

const fetchPage = (beforeId?: number) => {
  const query = { before_id: beforeId }
  return props.userId === null
    ? call('get', '/api/miniapp/score_records', { query })
    : call('get', '/api/miniapp/admin/user/{target_user_id}/score_records', {
        path: { target_user_id: props.userId },
        query,
      })
}

const hasMore = ref(false)
const { data: records, error, loading, load } = createResource(async () => {
  const page = await fetchPage()
  hasMore.value = page.has_more
  return page.items
})
void load()

const { busy, run } = useAction()
const loadMore = () =>
  run('more', async () => {
    if (!records.value?.length) return
    const page = await fetchPage(records.value[records.value.length - 1].id)
    records.value.push(...page.items)
    hasMore.value = page.has_more
  })
</script>

<template>
  <main class="page">
    <h1 class="page__title">积分明细</h1>
    <AppSection footer="只显示启用积分明细之后的变动，保留一年。">
      <StateView v-if="!records?.length" :loading="loading" :error="error" empty="还没有积分变动" @retry="load" />
      <AppCell
        v-for="record in records"
        :key="record.id"
        :title="scoreReasonLabel(record.reason, record.delta)"
        :subtitle="[record.detail, formatDateTime(record.created_at)].filter(Boolean).join(' · ')"
      >
        <template #value>
          <span class="delta" :class="{ 'delta--gain': record.delta > 0 }">
            {{ record.delta > 0 ? '+' : '−' }}{{ Math.abs(record.delta) }}
          </span>
          <small class="balance">余额 {{ record.balance }}</small>
        </template>
      </AppCell>
      <AppCell v-if="hasMore" action tone="accent" title="加载更多" :busy="busy !== null" @click="loadMore" />
    </AppSection>
  </main>
</template>

<style scoped>
.delta {
  display: block;
  color: var(--text);
  font-weight: 600;
}

.delta--gain {
  color: var(--ok);
}

.balance {
  font-size: 0.8125rem;
}
</style>
