<script setup lang="ts">
import { computed } from 'vue'
import { call } from '@/api/client'
import type { Lottery, LotteryWin } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useAction } from '@/lib/action'
import { showDialog } from '@/lib/feedback'
import { formatShortDateTime } from '@/lib/format'
import { LOTTERY_STATUS, PRIZE_STATUS } from '@/lib/giveaways'
import { createResource } from '@/lib/resource'

const { data: page, error, loading, load } = createResource(() => call('get', '/api/miniapp/lotteries'))
void load()

const isOpen = ({ status }: Lottery) => status === 'active' || status === 'drawing'
const ongoing = computed(() => page.value?.items.filter(isOpen) ?? [])
const ended = computed(() => page.value?.items.filter((item) => !isOpen(item)) ?? [])

function describe(lottery: Lottery): string {
  const time =
    lottery.status === 'active'
      ? `${formatShortDateTime(lottery.draw_at)} 开奖`
      : formatShortDateTime(lottery.ended_at ?? lottery.draw_at)
  return `${time} · ${lottery.entrant_count} 人参加${lottery.has_joined ? ' · 我已参加' : ''}`
}

const { busy, run } = useAction()
const showCode = (win: LotteryWin) =>
  run(`code-${win.id}`, async () => {
    const { code, message } = await call('get', '/api/miniapp/lottery_prizes/{winner_id}/code', {
      path: { winner_id: win.id },
    })
    await showDialog(`${code}\n\n${message}`, { title: win.prize_label, copyText: code })
  })
</script>

<template>
  <main class="page">
    <h1 class="page__title">抽奖</h1>
    <p class="page__lead">抽奖发在群里，点「参加抽奖」就算报名，开奖后 Bot 会私聊通知中奖者。</p>

    <StateView v-if="!page" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <AppSection v-if="page.is_admin">
        <AppCell to="/lotteries/new" tone="accent" title="发起抽奖" />
      </AppSection>

      <AppSection v-if="page.wins.length" title="我的奖品">
        <template v-for="win in page.wins" :key="win.id">
          <AppCell
            v-if="win.has_code"
            action
            :title="win.prize_label"
            :subtitle="`${win.lottery_title} · 点击查看激活码`"
            :busy="busy === `code-${win.id}`"
            :disabled="busy !== null"
            @click="showCode(win)"
          />
          <AppCell v-else :title="win.prize_label">
            <template #subtitle>
              {{ win.lottery_title }}<template v-if="win.detail"><br />{{ win.detail }}</template>
            </template>
            <template #value>
              <StatusBadge :tone="PRIZE_STATUS[win.status].tone">{{ PRIZE_STATUS[win.status].label }}</StatusBadge>
            </template>
          </AppCell>
        </template>
      </AppSection>

      <AppSection title="进行中">
        <StateView v-if="!ongoing.length" empty="现在没有进行中的抽奖" />
        <AppCell
          v-for="lottery in ongoing"
          :key="lottery.id"
          :to="`/lotteries/${lottery.id}`"
          :title="lottery.title"
          :subtitle="describe(lottery)"
        >
          <template v-if="lottery.status === 'drawing'" #value>
            <StatusBadge :tone="LOTTERY_STATUS.drawing.tone">{{ LOTTERY_STATUS.drawing.label }}</StatusBadge>
          </template>
        </AppCell>
      </AppSection>

      <AppSection v-if="ended.length" title="最近结束的">
        <AppCell
          v-for="lottery in ended"
          :key="lottery.id"
          :to="`/lotteries/${lottery.id}`"
          :title="lottery.title"
          :subtitle="describe(lottery)"
        >
          <template #value>
            <StatusBadge :tone="LOTTERY_STATUS[lottery.status].tone">
              {{ LOTTERY_STATUS[lottery.status].label }}
            </StatusBadge>
          </template>
        </AppCell>
      </AppSection>
    </template>
  </main>
</template>
