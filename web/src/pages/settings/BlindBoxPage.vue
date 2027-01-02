<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed, ref } from 'vue'
import { call } from '@/api/client'
import type { BlindBoxConfig, BoxPrize, BoxPrizeKind } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import ExpandCell from '@/components/ExpandCell.vue'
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
import BoxOutcomes from './BoxOutcomes.vue'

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
  return `价格、积分和扣分按续期价格的百分比计算，续期价格变化时一起变。${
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
  expanded.value = []
}
const range = (low: number | null, high: number | null, unit: string) =>
  `${low === high ? (low ?? 0) : `${low ?? 0}～${high ?? 0}`} ${unit}`.replace(' %', '%')
/** 一项内容能得到什么，例如「54～78 积分」。 */
function describePrize(prize: BoxPrize, index: number): string {
  const { label, amount } = BOX_PRIZE_KINDS[prize.kind]
  if (!amount) return label
  if (!isPointsKind(prize.kind)) return `${label} ${range(prize.min_amount, prize.max_amount, amount.unit)}`
  const points = terms.value?.prizes[index]
  const text = points
    ? range(points.min_amount, points.max_amount, '积分')
    : range(prize.min_amount, prize.max_amount, pointsUnit.value)
  return prize.kind === 'penalty' ? `扣 ${text}` : text
}
/** 积分是续期价格的多少，或其他奖品约合多少积分。 */
function describeWorth(prize: BoxPrize): string {
  if (prize.kind === 'empty') return '什么也没有'
  if (isPointsKind(prize.kind)) {
    return isRatio.value ? `续期价格的 ${range(prize.min_amount, prize.max_amount, '%')}` : ''
  }
  const server = serverOptions.value.find(({ value }) => value === prize.server_id)?.label
  const worth = values.value && estimateWorth(prize, values.value)
  const unpriced = prize.kind === 'traffic' ? '没有限制流量的媒体服务器' : '续期不需要积分'
  return [
    needsServer(prize.kind) && server,
    worth && `约合 ${range(...worth, '积分')}`,
    worth === null && `${unpriced}，无法换算`,
  ]
    .filter(Boolean)
    .join(' · ')
}
const returnsNote = computed(() => {
  const has = (...kinds: BoxPrizeKind[]) => state.form.prizes.some(({ kind }) => kinds.includes(kind))
  return [
    '仅管理员可见。',
    has('signup_code', 'renew_code', 'extend', 'traffic') &&
      '激活码、有效期和流量包按折扣前的兑换价格换算，一个月按 30 天算。',
    has('extend', 'traffic') && '没有媒体账号的成员开不出有效期和流量包，实际概率会有所不同。',
  ]
    .filter(Boolean)
    .join('')
})

const unitOf = (kind: BoxPrizeKind) =>
  isPointsKind(kind) ? pointsUnit.value : BOX_PRIZE_KINDS[kind].amount?.unit
const maxOf = (kind: BoxPrizeKind) =>
  isRatio.value && isPointsKind(kind) ? MAX_PERCENT : BOX_PRIZE_KINDS[kind].amount?.max

function createPrize(kind: BoxPrizeKind, weight = 10): BoxPrize {
  const initial = BOX_PRIZE_KINDS[kind].amount?.initial ?? 0
  const server = needsServer(kind) ? (serverOptions.value[0]?.value ?? null) : null
  return { kind, weight, min_amount: initial, max_amount: initial, server_id: server }
}

/** 各项内容是否展开，顺序与内容相同。 */
const expanded = ref<boolean[]>([])
function addPrize() {
  expanded.value[state.form.prizes.length] = true
  state.form.prizes.push(createPrize('points'))
}
function removePrize(index: number) {
  state.form.prizes.splice(index, 1)
  expanded.value.splice(index, 1)
}
function reset() {
  state.reset()
  expanded.value = []
}
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="reset">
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

    <AppSection title="价格与次数">
      <SelectField
        :model-value="state.form.points_mode"
        label="计算方式"
        :options="[
          { value: 'ratio', label: '续期价格的比例' },
          { value: 'fixed', label: '固定积分' },
        ]"
        :note="modeNote"
        @update:model-value="changeMode"
      />
      <NumberField
        v-model="state.form.price"
        label="每次扣除"
        :note="isRatio && terms ? `现在是 ${terms.price} 积分` : undefined"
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

    <AppSection title="收益预估" :footer="returnsNote">
      <StateView v-if="!returns || !terms" :loading="loading" :error="error" @retry="load" />
      <template v-else>
        <BoxOutcomes :returns="returns" />
        <AppCell :title="`花 ${terms.price || 0} 积分，平均返还 ${returns.average} 积分`" :subtitle="netNote" />
        <AppCell
          v-if="!isRecommended"
          action
          tone="accent"
          title="使用推荐的价格与内容"
          subtitle="回本最多，赚其次，亏最少；会替换现在的价格和全部内容"
          @click="applyRecommended"
        />
      </template>
    </AppSection>
    <p v-if="warning" class="notice notice--warn"><TriangleAlert :size="20" aria-hidden="true" />{{ warning }}</p>

    <AppSection title="盒子里的内容" footer="点一项可以修改。右侧是开出的概率，由各项的权重决定。">
      <ExpandCell
        v-for="(prize, index) in state.form.prizes"
        :key="index"
        :model-value="expanded[index] ?? false"
        :title="describePrize(prize, index)"
        :subtitle="describeWorth(prize)"
        :value="percent(prize)"
        @update:model-value="expanded[index] = $event"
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
            label="最少"
            :note="prize.kind === 'traffic' ? '100% 相当于一份流量包' : undefined"
            :unit="unitOf(prize.kind)"
            :min="BOX_PRIZE_KINDS[prize.kind].amount!.min"
            :max="maxOf(prize.kind)"
          />
          <NumberField
            v-model="prize.max_amount"
            label="最多"
            :unit="unitOf(prize.kind)"
            :min="prize.min_amount"
            :max="maxOf(prize.kind)"
          />
        </template>
        <NumberField v-model="prize.weight" label="权重" note="越大越容易开出" :min="1" :max="10000" />
        <AppCell
          v-if="state.form.prizes.length > 1"
          action
          tone="danger"
          title="删除这项内容"
          @click="removePrize(index)"
        />
      </ExpandCell>
      <AppCell
        v-if="state.form.prizes.length < MAX_PRIZES"
        action
        tone="accent"
        title="添加内容"
        @click="addPrize"
      />
    </AppSection>
  </AppForm>
</template>
