<script setup lang="ts">
import { computed, onScopeDispose, watch } from 'vue'
import { call } from '@/api/client'
import type { LotteryWinner } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { formatDateTime } from '@/lib/format'
import { AUDIENCES, LOTTERY_STATUS, PRIZE_STATUS } from '@/lib/giveaways'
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

async function handlePrize(winner: LotteryWinner, action: 'retry' | 'delivered') {
  const isRetry = action === 'retry'
  const isConfirmed = await confirmDialog({
    title: isRetry ? '重新发放这份奖品？' : '标记为已发放？',
    message: isRetry
      ? `会再次给 ${winner.name} 发放「${winner.prize_label}」。请先确认对方还没有收到。`
      : `表示您已经把「${winner.prize_label}」交给 ${winner.name}，程序不会再发放。`,
    confirmText: isRetry ? '重新发放' : '已发放',
  })
  if (!isConfirmed) return
  await run(`${action}-${winner.id}`, async () => {
    try {
      const path = isRetry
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
        <div v-for="winner in lottery.winners" :key="winner.id" class="winner">
          <div class="winner__head">
            <span class="winner__name">{{ winner.name }}<strong v-if="winner.is_me">（我）</strong></span>
            <StatusBadge v-if="winner.status" :tone="PRIZE_STATUS[winner.status].tone">
              {{ PRIZE_STATUS[winner.status].label }}
            </StatusBadge>
          </div>
          <p class="winner__prize">{{ winner.prize_label }}</p>
          <p v-if="winner.detail" class="winner__prize">{{ winner.detail }}</p>
          <div v-if="winner.status === 'manual' || winner.status === 'failed'" class="winner__actions">
            <button
              v-if="winner.status === 'failed'"
              type="button"
              class="text-button"
              :disabled="busy !== null"
              @click="handlePrize(winner, 'retry')"
            >
              重新发放
            </button>
            <button
              type="button"
              class="text-button"
              :disabled="busy !== null"
              @click="handlePrize(winner, 'delivered')"
            >
              标记为已发放
            </button>
          </div>
        </div>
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

<style scoped>
.winner {
  padding: 12px var(--cell-x);
}

.winner__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.winner__name {
  min-width: 0;
  overflow-wrap: anywhere;
}

.winner__prize {
  margin-top: 2px;
  color: var(--muted);
  font-size: 0.875rem;
}

.winner__actions {
  display: flex;
  gap: 20px;
}
</style>
