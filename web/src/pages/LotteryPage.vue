<script setup lang="ts">
import { computed, onScopeDispose, watch } from 'vue'
import { call } from '@/api/client'
import type { LotteryWinner } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import PrizeRow from '@/components/PrizeRow.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { formatDateTime } from '@/lib/format'
import { AUDIENCES, LOTTERY_STATUS } from '@/lib/giveaways'
import { createResource } from '@/lib/resource'
import { openLink } from '@/lib/telegram'

const props = defineProps<{ lotteryId: number }>()
const {
  data: lottery,
  error,
  loading,
  load,
} = createResource(() =>
  call('get', '/api/miniapp/lotteries/{lottery_id}', { path: { lottery_id: props.lotteryId } }),
)
void load()

/** 开奖与发奖在后台进行，完成前定时刷新。 */
let timer = 0
watch(lottery, (data) => {
  window.clearTimeout(timer)
  const isBusy =
    data?.status === 'drawing' ||
    data?.winners.some(({ status }) => status === 'pending' || status === 'delivering')
  if (isBusy) timer = window.setTimeout(load, 2000)
})
onScopeDispose(() => window.clearTimeout(timer))

const audience = computed(() => AUDIENCES.find(({ value }) => value === lottery.value?.audience)?.label)
const drawRule = computed(() => {
  const data = lottery.value
  if (!data) return ''
  return formatDateTime(data.draw_at) + (data.max_entrants ? `，或满 ${data.max_entrants} 人` : '')
})

const { busy, run } = useAction()
async function finish(action: 'draw' | 'cancel') {
  const isDraw = action === 'draw'
  const isConfirmed = await confirmDialog({
    title: isDraw ? '现在开奖？' : '取消这次抽奖？',
    message: isDraw
      ? `从已参加的 ${lottery.value?.entrant_count ?? 0} 人中抽取，开奖后不能撤回。`
      : '取消后不再开奖，群里的卡片会标为已取消。',
    confirmText: isDraw ? '立即开奖' : '取消抽奖',
    danger: !isDraw,
  })
  if (!isConfirmed) return
  await run(action, async () => {
    try {
      const path = isDraw
        ? ('/api/miniapp/lotteries/{lottery_id}/draw' as const)
        : ('/api/miniapp/lotteries/{lottery_id}/cancel' as const)
      const result = await call('post', path, { path: { lottery_id: props.lotteryId } })
      showResult(result.message, '已处理')
    } finally {
      void load()
    }
  })
}

function handlePrize(winner: LotteryWinner, action: 'retry' | 'delivered') {
  void run(`${action}-${winner.id}`, async () => {
    try {
      const path =
        action === 'retry'
          ? ('/api/miniapp/lottery_prizes/{winner_id}/retry' as const)
          : ('/api/miniapp/lottery_prizes/{winner_id}/delivered' as const)
      const result = await call('post', path, { path: { winner_id: winner.id } })
      showResult(result.message, '已处理')
    } finally {
      void load()
    }
  })
}
</script>

<template>
  <main class="page">
    <StateView v-if="!lottery" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <h1 class="page__title">{{ lottery.title }}</h1>
      <p v-if="lottery.description" class="page__lead prewrap">{{ lottery.description }}</p>

      <AppSection>
        <AppCell title="状态">
          <template #value>
            <StatusBadge :tone="LOTTERY_STATUS[lottery.status].tone">
              {{ LOTTERY_STATUS[lottery.status].label }}
            </StatusBadge>
          </template>
        </AppCell>
        <AppCell v-if="lottery.status === 'active'" title="开奖时间" :subtitle="drawRule" />
        <AppCell v-else-if="lottery.ended_at" title="结束时间" :subtitle="formatDateTime(lottery.ended_at)" />
        <AppCell title="参加资格" :subtitle="audience" />
        <AppCell
          title="参加人数"
          :value="`${lottery.entrant_count} 人`"
          :subtitle="lottery.has_joined ? '我已参加' : undefined"
        />
        <AppCell
          v-if="lottery.message_url"
          action
          tone="accent"
          :title="lottery.status === 'active' && !lottery.has_joined ? '去群里参加' : '在群里查看'"
          @click="openLink(lottery.message_url)"
        />
      </AppSection>

      <AppSection title="奖品">
        <AppCell
          v-for="(prize, index) in lottery.prizes"
          :key="index"
          :title="prize.label"
          :value="`${prize.quantity} 份`"
        />
      </AppSection>

      <AppSection v-if="lottery.status === 'finished'" title="中奖名单">
        <StateView v-if="!lottery.winners.length" empty="没有人中奖" />
        <PrizeRow
          v-for="winner in lottery.winners"
          :key="winner.id"
          :name="winner.name"
          :label="winner.prize_label"
          :detail="winner.detail"
          :status="winner.status"
          :is-me="winner.is_me"
          :disabled="busy !== null"
          @handle="handlePrize(winner, $event)"
        />
      </AppSection>

      <AppSection v-if="lottery.is_admin && (lottery.status === 'active' || lottery.status === 'drawing')">
        <AppCell
          action
          tone="accent"
          title="立即开奖"
          :busy="busy === 'draw'"
          :disabled="busy !== null"
          @click="finish('draw')"
        />
        <AppCell
          v-if="lottery.status === 'active'"
          action
          tone="danger"
          title="取消抽奖"
          :busy="busy === 'cancel'"
          :disabled="busy !== null"
          @click="finish('cancel')"
        />
      </AppSection>
    </template>
  </main>
</template>
