<script setup lang="ts">
import { computed } from 'vue'
import { call } from '@/api/client'
import type { BlindBox } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import PrizeRow from '@/components/PrizeRow.vue'
import StatGrid from '@/components/StatGrid.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useAction } from '@/lib/action'
import { showPrizeCode } from '@/lib/credentials'
import { showResult } from '@/lib/feedback'
import { formatShortDateTime } from '@/lib/format'
import { BLIND_BOX_STATUS } from '@/lib/giveaways'
import { createResource } from '@/lib/resource'

const { data: page, error, loading, load } = createResource(() => call('get', '/api/miniapp/blind_boxes'))
void load()

const stats = computed(() => {
  if (!page.value) return []
  const { price, score, daily_limit: limit, opened_today: opened } = page.value
  return [
    { label: '每次', value: price, unit: '积分' },
    { label: '我的积分', value: score },
    limit
      ? { label: '今天还能开', value: Math.max(0, limit - opened), unit: '次' }
      : { label: '今天已开', value: opened, unit: '次' },
  ]
})
const oddsNote = computed(
  () =>
    '每次打开都按这个概率随机，和之前开出过什么无关。' +
    (page.value?.is_odds_public ? '' : '成员看不到这些内容，可以在「系统设置 → 盲盒」中公开。'),
)
const describe = (box: BlindBox) =>
  [formatShortDateTime(box.opened_at), `花费 ${box.price} 积分`, box.has_code && '点击查看激活码']
    .filter(Boolean)
    .join(' · ')

const { busy, run } = useAction()
const showCode = (box: BlindBox) =>
  run(`code-${box.id}`, async () => {
    const prize = await call('get', '/api/miniapp/blind_boxes/{box_id}/code', {
      path: { box_id: box.id },
    })
    await showPrizeCode(box.label, prize)
  })
const handleFailure = (boxId: number, action: 'retry' | 'delivered') =>
  run(`${action}-${boxId}`, async () => {
    try {
      const path =
        action === 'retry'
          ? ('/api/miniapp/blind_boxes/{box_id}/retry' as const)
          : ('/api/miniapp/blind_boxes/{box_id}/delivered' as const)
      const result = await call('post', path, { path: { box_id: boxId } })
      showResult(result.message, '已处理')
    } finally {
      void load()
    }
  })
</script>

<template>
  <main class="page">
    <h1 class="page__title">盲盒</h1>
    <p class="page__lead">在群里发送 /box 请求盲盒，点「打开」后才会扣除积分。{{ page?.risk }}</p>

    <StateView v-if="!page" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <AppSection :footer="page.refusal || undefined">
        <StatGrid :stats="stats" />
      </AppSection>

      <AppSection v-if="page.failures.length" title="等待核对">
        <PrizeRow
          v-for="item in page.failures"
          :key="item.id"
          :name="item.name"
          :label="item.label"
          :detail="`${formatShortDateTime(item.opened_at)} ${item.detail}`"
          status="failed"
          :user-id="item.user_id"
          :disabled="busy !== null"
          @handle="handleFailure(item.id, $event)"
        />
      </AppSection>

      <AppSection v-if="page.odds.length" title="能开出什么" :footer="oddsNote">
        <AppCell
          v-for="(item, index) in page.odds"
          :key="index"
          :title="item.label"
          :subtitle="item.unavailable ? `您不会开出：${item.unavailable}` : undefined"
          :value="item.unavailable ? '—' : `${item.percent}%`"
        />
      </AppSection>

      <AppSection title="我的记录">
        <StateView v-if="!page.items.length" empty="还没有开过盲盒" />
        <template v-for="box in page.items" :key="box.id">
          <AppCell
            v-if="box.has_code"
            action
            :title="box.label"
            :subtitle="describe(box)"
            :busy="busy === `code-${box.id}`"
            :disabled="busy !== null"
            @click="showCode(box)"
          />
          <AppCell v-else :title="box.label">
            <template #subtitle>
              {{ describe(box) }}<template v-if="box.detail"><br />{{ box.detail }}</template>
            </template>
            <template v-if="box.status !== 'opened'" #value>
              <StatusBadge :tone="BLIND_BOX_STATUS[box.status].tone">
                {{ BLIND_BOX_STATUS[box.status].label }}
              </StatusBadge>
            </template>
          </AppCell>
        </template>
      </AppSection>
    </template>
  </main>
</template>
