<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed } from 'vue'
import { call } from '@/api/client'
import type { BlindBoxConfig, BoxPrize, BoxPrizeKind } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import StateView from '@/components/StateView.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import {
  convertTerms,
  estimateReturns,
  estimateWorth,
  isPointsKind,
  MAX_PERCENT,
  percentToPoints,
  pointsToPercent,
} from '@/lib/boxReturns'
import { BOX_PRIZE_KINDS, needsServer, useCodeServers } from '@/lib/giveaways'
import { createResource } from '@/lib/resource'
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
const { data: values, error, loading, load } = createResource(() => call('get', '/api/settings/system/blind_box/values'))
void load()
const isRatio = computed(() => state.form.points_mode === 'ratio')
const pointsUnit = computed(() => (isRatio.value ? '%' : '积分'))
/** 已折算成积分的价格与内容；读取到续期价格之前为空。 */
const terms = computed(() => {
  const renewScore = values.value?.code
  if (renewScore === undefined) return undefined
  return isRatio.value ? convertTerms(state.form, (value) => percentToPoints(value, renewScore)) : state.form
})
/** 切换方式时换算已经填好的数字，赚亏的程度保持不变。 */
function changeMode(mode: BlindBoxConfig['points_mode']) {
  const renewScore = values.value?.code || 100
  const convert = mode === 'ratio' ? pointsToPercent : percentToPoints
  Object.assign(
    state.form,
    convertTerms(state.form, (value) => convert(value, renewScore)),
    { points_mode: mode },
  )
}
const modeNote = computed(() => {
  if (!isRatio.value) return '数字固定不变。成员积分普遍变多后，需要自己调整。'
  const isFixed = system.value.points_renew_mode === 'fixed'
  return `下面的价格、积分奖品和扣分都按续期价格的百分比计算，续期价格变化时一起变，赚亏的概率基本不变。${
    isFixed ? '续期价格现在是固定的，想随成员积分变化，请在「积分与签到」中改为按积分中位数计价。' : ''
  }`
})

const returns = computed(
  () =>
    values.value && terms.value && estimateReturns(terms.value.prizes, terms.value.price || 0, values.value),
)
const round = (value: number) => Math.round(value * 100) / 100
/** 成员平均每次净赚的积分，亏时为负数。 */
const net = computed(() => round((returns.value?.average ?? 0) - (terms.value?.price || 0)))
const netNote = computed(() => {
  if (!net.value) return '成员平均不赚不亏'
  const limit = state.form.daily_limit || 0
  const each = `成员平均每次净${net.value > 0 ? '赚' : '亏'} ${Math.abs(net.value)} 积分`
  return limit > 1 ? `${each}，每天开满 ${limit} 次共 ${round(Math.abs(net.value) * limit)} 积分` : each
})
/** 平均会赚时积分越发越多，次数不限或赚得太多都需要提醒。 */
const warning = computed(() => {
  if (!returns.value || net.value <= 0) return ''
  if (!state.form.daily_limit) return '成员平均会赚又不限次数，积分会越发越多，建议限制每天的次数。'
  const isTooMuch = net.value > (terms.value?.price || 0) * 0.2
  return isTooMuch ? '平均返还比价格高出 20% 以上，积分会发得很快。' : ''
})
const isRecommended = computed(() => {
  const best = values.value?.recommended
  const pick = ({ points_mode, price, prizes }: BlindBoxConfig) => JSON.stringify([points_mode, price, prizes])
  return !best || pick(best) === pick(state.form)
})
function applyRecommended() {
  const best = values.value?.recommended
  if (!best) return
  const { points_mode, price, prizes } = best
  Object.assign(state.form, { points_mode, price, prizes: prizes.map((prize) => ({ ...prize })) })
}
/** 折合多少积分；已经直接以积分填写的和空盒不用说明。 */
function describeWorth(index: number): string | undefined {
  const prize = terms.value?.prizes[index]
  if (!values.value || !prize || prize.kind === 'empty') return undefined
  const isPoints = isPointsKind(prize.kind)
  if (isPoints && !isRatio.value) return undefined
  const worth = isPoints ? [prize.min_amount, prize.max_amount] : estimateWorth(prize, values.value)
  if (!worth) {
    const reason = prize.kind === 'traffic' ? '没有限制流量的媒体服务器' : '续期不需要积分'
    return `${reason}，无法换算，不计入平均返还`
  }
  const [low, high] = worth
  const range = low === high ? low : `${low}～${high}`
  return isPoints ? `按现在的续期价格是 ${range} 积分` : `按兑换价格约合 ${range} 积分`
}

const unitOf = (kind: BoxPrizeKind) =>
  isPointsKind(kind) ? pointsUnit.value : BOX_PRIZE_KINDS[kind].amount?.unit
const maxOf = (kind: BoxPrizeKind) =>
  isRatio.value && isPointsKind(kind) ? MAX_PERCENT : BOX_PRIZE_KINDS[kind].amount?.max

function createPrize(kind: BoxPrizeKind, weight = 10): BoxPrize {
  const initial = BOX_PRIZE_KINDS[kind].amount?.initial ?? 0
  const server = needsServer(kind) ? (serverOptions.value[0]?.value ?? null) : null
  return { kind, weight, min_amount: initial, max_amount: initial, server_id: server }
}
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="开启后，成员在群里发送 /box 请求盲盒，点「打开」时扣除积分。">
      <SwitchCell v-model="state.form.enabled" title="开放盲盒" />
      <SwitchCell
        v-model="state.form.show_odds"
        title="向成员公开内容与概率"
        subtitle="关闭时，成员只能看到是否可能开出空盒或扣分"
      />
    </AppSection>
    <p v-if="state.form.enabled && !system.enable_points" class="notice notice--warn">
      <TriangleAlert :size="20" aria-hidden="true" />积分功能已关闭，盲盒暂时不能使用。
    </p>

    <AppSection title="积分计算方式" :footer="modeNote">
      <SelectField
        :model-value="state.form.points_mode"
        label="计算方式"
        :options="[
          { value: 'ratio', label: '续期价格的比例' },
          { value: 'fixed', label: '固定积分' },
        ]"
        @update:model-value="changeMode"
      />
    </AppSection>

    <AppSection title="价格与次数">
      <NumberField
        v-model="state.form.price"
        label="每次扣除"
        :note="isRatio && terms ? `按现在的续期价格是 ${terms.price} 积分` : undefined"
        :unit="pointsUnit"
        :min="1"
        :max="isRatio ? MAX_PERCENT : 1000000"
      />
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

    <AppSection
      title="收益预估"
      footer="仅管理员可见。激活码、有效期和流量包按折扣前的兑换价格换算，一个月按 30 天算。没有媒体账号的成员开不出有效期和流量包，实际概率会有所不同。"
    >
      <StateView v-if="!returns" :loading="loading" :error="error" @retry="load" />
      <template v-else>
        <AppCell title="平均每次返还" :subtitle="netNote" :value="`${returns.average} 积分`" />
        <AppCell title="赚" :value="`${returns.win}%`" />
        <AppCell title="刚好回本" :value="`${returns.even}%`" />
        <AppCell title="亏" :value="`${returns.lose}%`" />
        <AppCell v-if="returns.unpriced" title="无法换算的奖品" :value="`${returns.unpriced}%`" />
        <AppCell
          v-if="!isRecommended"
          action
          tone="accent"
          title="使用推荐的价格与内容"
          subtitle="回本最多，赚其次，亏最少，平均略赚；会替换下面的全部内容，保存后生效"
          @click="applyRecommended"
        />
      </template>
    </AppSection>
    <p v-if="warning" class="notice notice--warn"><TriangleAlert :size="20" aria-hidden="true" />{{ warning }}</p>

    <AppSection
      v-for="(prize, index) in state.form.prizes"
      :key="index"
      :title="`内容 ${index + 1} · 概率 ${percent(prize)}`"
      :footer="describeWorth(index)"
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
          :unit="unitOf(prize.kind)"
          :min="BOX_PRIZE_KINDS[prize.kind].amount!.min"
          :max="maxOf(prize.kind)"
        />
        <NumberField
          v-model="prize.max_amount"
          :label="`${BOX_PRIZE_KINDS[prize.kind].label}（最多）`"
          :unit="unitOf(prize.kind)"
          :min="prize.min_amount"
          :max="maxOf(prize.kind)"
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
