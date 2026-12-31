<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed } from 'vue'
import { call } from '@/api/client'
import type { BoxPrize, BoxPrizeKind } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { BOX_PRIZE_KINDS, needsServer, useCodeServers } from '@/lib/giveaways'
import { useSystem, useSystemForm } from '@/stores/settings'

const MAX_PRIZES = 20

const system = useSystem()
const state = useSystemForm(
  (s) => s.blind_box,
  (form) => call('post', '/api/settings/system/blind_box', { body: form }),
)
const serverOptions = useCodeServers()
const kindOptions = computed(() =>
  Object.entries(BOX_PRIZE_KINDS)
    .map(([value, { label }]) => ({ value: value as BoxPrizeKind, label }))
    .filter(({ value }) => !needsServer(value) || serverOptions.value.length > 0),
)

const totalWeight = computed(() => state.form.prizes.reduce((sum, { weight }) => sum + (weight || 0), 0))
const percent = ({ weight }: BoxPrize) =>
  totalWeight.value ? `${Math.round(((weight || 0) / totalWeight.value) * 10_000) / 100}%` : '—'
/** 平均每次返还的积分；其他奖品不折算。 */
const averagePoints = computed(() => {
  const total = state.form.prizes.reduce((sum, { kind, weight, min_amount: min, max_amount: max }) => {
    const sign = kind === 'points' ? 1 : kind === 'penalty' ? -1 : 0
    return sum + (sign * (weight || 0) * ((min || 0) + (max || 0))) / 2
  }, 0)
  return totalWeight.value ? Math.round((total / totalWeight.value) * 10) / 10 : 0
})

function createPrize(kind: BoxPrizeKind, weight = 10): BoxPrize {
  const initial = BOX_PRIZE_KINDS[kind].amount?.initial ?? 0
  const server = needsServer(kind) ? (serverOptions.value[0]?.value ?? null) : null
  return { kind, weight, min_amount: initial, max_amount: initial, server_id: server }
}
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="开启后，成员在群里发送 /box 请求盲盒，点「打开」时扣除积分。概率会在小程序「盲盒」中公开。">
      <SwitchCell v-model="state.form.enabled" title="开放盲盒" />
    </AppSection>
    <p v-if="state.form.enabled && !system.enable_points" class="notice notice--warn">
      <TriangleAlert :size="20" aria-hidden="true" />积分功能已关闭，盲盒暂时不能使用。
    </p>

    <AppSection title="价格与次数">
      <NumberField v-model="state.form.price" label="每次扣除" unit="积分" :min="1" :max="1000000" />
      <NumberField
        v-model="state.form.daily_limit"
        label="每人每天最多"
        note="0 表示不限"
        unit="次"
        :min="0"
        :max="100"
      />
      <NumberField
        v-model="state.form.keep_minutes"
        label="结果在群里保留"
        note="到时间自动删除，0 表示一直保留"
        unit="分钟"
        :min="0"
        :max="1440"
      />
    </AppSection>

    <AppSection footer="只计算积分和扣分，激活码、有效期和流量包没有折算在内。">
      <AppCell title="平均每次返还" :value="`${averagePoints} 积分`" />
    </AppSection>
    <p v-if="averagePoints >= state.form.price" class="notice notice--warn">
      <TriangleAlert :size="20" aria-hidden="true" />平均返还不低于价格，成员开得越多，积分越多。
    </p>

    <AppSection
      v-for="(prize, index) in state.form.prizes"
      :key="index"
      :title="`内容 ${index + 1} · 概率 ${percent(prize)}`"
    >
      <SelectField
        :model-value="prize.kind"
        label="类型"
        :options="kindOptions"
        @update:model-value="state.form.prizes[index] = createPrize($event, prize.weight)"
      />
      <SelectField
        v-if="needsServer(prize.kind)"
        v-model="prize.server_id"
        label="媒体服务器"
        :options="serverOptions"
        stacked
      />
      <template v-if="BOX_PRIZE_KINDS[prize.kind].amount">
        <NumberField
          v-model="prize.min_amount"
          :label="`${BOX_PRIZE_KINDS[prize.kind].label}（最少）`"
          :note="prize.kind === 'traffic' ? '100% 相当于一份流量包' : undefined"
          :unit="BOX_PRIZE_KINDS[prize.kind].amount!.unit"
          :min="BOX_PRIZE_KINDS[prize.kind].amount!.min"
          :max="BOX_PRIZE_KINDS[prize.kind].amount!.max"
        />
        <NumberField
          v-model="prize.max_amount"
          :label="`${BOX_PRIZE_KINDS[prize.kind].label}（最多）`"
          :unit="BOX_PRIZE_KINDS[prize.kind].amount!.unit"
          :min="prize.min_amount"
          :max="BOX_PRIZE_KINDS[prize.kind].amount!.max"
        />
      </template>
      <NumberField
        v-model="prize.weight"
        label="权重"
        :note="index === 0 ? '权重越大越容易开出' : undefined"
        :min="1"
        :max="10000"
      />
      <AppCell
        v-if="state.form.prizes.length > 1"
        action
        tone="danger"
        title="删除这项内容"
        @click="state.form.prizes.splice(index, 1)"
      />
    </AppSection>
    <AppSection v-if="state.form.prizes.length < MAX_PRIZES">
      <AppCell action tone="accent" title="添加内容" @click="state.form.prizes.push(createPrize('points'))" />
    </AppSection>
  </AppForm>
</template>
