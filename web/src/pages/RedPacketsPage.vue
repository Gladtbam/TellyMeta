<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { call } from '@/api/client'
import type { GiveawayAudience, RedPacket } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import NumberField from '@/components/NumberField.vue'
import RedPacketCard from '@/components/RedPacketCard.vue'
import SelectField from '@/components/SelectField.vue'
import StateView from '@/components/StateView.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { maxLength } from '@/lib/fieldError'
import { findInvalidControl } from '@/lib/form'
import { AUDIENCES } from '@/lib/giveaways'
import { createResource } from '@/lib/resource'

const { data: page, error, loading, load } = createResource(() => call('get', '/api/miniapp/red_packets'))
void load()

const SPLITS = [
  { value: 'random' as const, label: '拼手气' },
  { value: 'equal' as const, label: '平均分' },
]
const form = reactive({
  total_points: 30 as number | null,
  shares: 5 as number | null,
  split: 'random' as 'random' | 'equal',
  audience: 'all' as GiveawayAudience,
  note: '',
  is_system: false,
})
const open = ref(false)
function openForm() {
  form.shares = Math.max(form.shares ?? 0, page.value?.min_shares ?? 1)
  open.value = true
}

/** 平均分时提示每人能拿多少，避免提交后才发现除不尽。 */
const splitNote = computed(() => {
  const { total_points: total, shares, split } = form
  if (!total || !shares) return undefined
  if (total < shares) return '每个红包至少要有 1 积分'
  if (split === 'random') return '每个红包的积分随机，至少 1 积分'
  return total % shares ? '总积分必须能被个数整除' : `每人 ${total / shares} 积分`
})
const isSplittable = computed(() => {
  const { total_points: total, shares, split } = form
  return Boolean(total && shares && total >= shares && (split === 'random' || total % shares === 0))
})
const budget = computed(() => {
  const data = page.value
  if (!data) return ''
  const left = data.daily_left === null ? '' : `，今天还能发出 ${data.daily_left} 积分`
  return `您有 ${data.score} 积分${left}。没抢完的积分在 ${data.expire_hours} 小时后退回。`
})

const fields = ref<HTMLElement | null>(null)
const { busy, run } = useAction()
const submit = () =>
  run('send', async () => {
    const invalid = fields.value && findInvalidControl(fields.value)
    if (invalid) return invalid.focus()
    const { total_points, shares, split, ...rest } = form
    if (total_points === null || shares === null || !isSplittable.value) return
    try {
      const result = await call('post', '/api/miniapp/red_packets', {
        idempotent: true,
        body: { ...rest, total_points, shares, is_random: split === 'random' },
      })
      open.value = false
      form.note = ''
      showResult(result.message, '红包已发出')
    } finally {
      // 网络中断时红包可能已经发出，无论成败都以最新状态为准
      void load()
    }
  })

async function close(packet: RedPacket) {
  const left = packet.total_points - packet.claimed_points
  const isConfirmed = await confirmDialog({
    title: '提前结束这个红包？',
    message: packet.is_system ? '还没抢完的红包不能再领取。' : `没抢完的 ${left} 积分会退回给发送者。`,
    confirmText: '结束红包',
    danger: true,
  })
  if (!isConfirmed) return
  await run(`close-${packet.id}`, async () => {
    try {
      const result = await call('post', '/api/miniapp/red_packets/{packet_id}/close', {
        path: { packet_id: packet.id },
      })
      showResult(result.message, '红包已结束')
    } finally {
      void load()
    }
  })
}
</script>

<template>
  <main class="page">
    <h1 class="page__title">红包</h1>
    <p class="page__lead">红包发到群里，成员点按钮领取积分，每人每个红包只能抢一次。</p>

    <StateView v-if="!page" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <AppSection v-if="!page.refusal" :footer="budget">
        <AppCell action tone="accent" title="发红包" @click="openForm" />
      </AppSection>
      <AppSection title="进行中和我参与的" :footer="page.refusal || undefined">
        <StateView v-if="!page.items.length" empty="还没有红包" />
        <RedPacketCard
          v-for="packet in page.items"
          :key="packet.id"
          :packet="packet"
          :busy="busy !== null"
          @close="close(packet)"
        />
      </AppSection>

      <BottomSheet v-model="open" title="发红包">
        <div ref="fields" class="stack">
          <AppSection>
            <NumberField v-model="form.total_points" label="总积分" unit="积分" :min="1" :max="1000000" />
            <NumberField v-model="form.shares" label="红包个数" unit="个" :min="page.min_shares" :max="100" />
            <SelectField v-model="form.split" label="分配方式" :options="SPLITS" :note="splitNote" />
          </AppSection>
          <AppSection>
            <SelectField v-model="form.audience" label="谁可以抢" :options="AUDIENCES" stacked />
            <TextField v-model="form.note" label="祝福语" placeholder="恭喜发财，大吉大利" :validate="maxLength(40)" />
          </AppSection>
          <AppSection v-if="page.is_admin">
            <SwitchCell v-model="form.is_system" title="由系统出积分" subtitle="不扣您的积分，没抢完的也不退回" />
          </AppSection>
        </div>
        <template #footer>
          <button type="button" class="button" :disabled="busy !== null || !isSplittable" @click="submit">
            {{ busy === 'send' ? '正在发出…' : '发到群里' }}
          </button>
        </template>
      </BottomSheet>
    </template>
  </main>
</template>
