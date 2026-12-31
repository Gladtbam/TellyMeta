<script setup lang="ts">
import { computed, watch } from 'vue'
import { useRouter } from 'vue-router'
import { call } from '@/api/client'
import type { GiveawayAudience, PrizeKind } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import TextField from '@/components/TextField.vue'
import { showResult } from '@/lib/feedback'
import { useForm } from '@/lib/form'
import { hoursLaterInput } from '@/lib/format'
import { AUDIENCES, maxLength, needsAccount, needsServer, PRIZE_KINDS } from '@/lib/giveaways'
import { SERVER_TYPE_LABELS } from '@/lib/server'
import { settings } from '@/stores/settings'

const MAX_PRIZES = 10

interface PrizeForm {
  kind: PrizeKind
  amount: number | null
  server_id: number | null
  name: string
  quantity: number | null
}

const router = useRouter()
const { servers } = settings
void servers.load()
const serverOptions = computed(() =>
  (servers.data.value ?? [])
    .filter(({ server_type: type, is_enabled }) => is_enabled && (type === 'emby' || type === 'jellyfin'))
    .map(({ id, name, server_type }) => ({
      value: id,
      label: `${name}（${SERVER_TYPE_LABELS[server_type] ?? server_type}）`,
    })),
)
const kindOptions = computed(() =>
  Object.entries(PRIZE_KINDS)
    .map(([value, { label }]) => ({ value: value as PrizeKind, label }))
    .filter(({ value }) => !needsServer(value) || serverOptions.value.length > 0),
)

const createPrize = (): PrizeForm => ({ kind: 'points', amount: 50, server_id: null, name: '', quantity: 1 })
const state = useForm(
  {
    title: '',
    description: '',
    audience: 'all' as GiveawayAudience,
    draw_at: hoursLaterInput(24),
    max_entrants: 0 as number | null,
    prizes: [createPrize()],
  },
  async ({ prizes, max_entrants, draw_at, ...form }) => {
    const created = await call('post', '/api/miniapp/lotteries', {
      body: {
        ...form,
        audience: audience.value,
        draw_at: new Date(draw_at).toISOString(),
        max_entrants: max_entrants ?? 0,
        prizes: prizes.map((prize) => ({ ...prize, amount: prize.amount ?? 0, quantity: prize.quantity ?? 1 })),
      },
    })
    createdId = created.id
    showResult(created.message, '抽奖已发到群里')
  },
)
let createdId = 0

const isAccountOnly = computed(() => state.form.prizes.some(({ kind }) => needsAccount(kind)))
/** 延长有效期与流量包只能发到媒体账号上，因此强制限制参加资格。 */
const audience = computed({
  get: () => (isAccountOnly.value ? 'media' : state.form.audience),
  set: (value) => {
    state.form.audience = value
  },
})

function changeKind(prize: PrizeForm, kind: PrizeKind) {
  prize.kind = kind
  prize.amount = PRIZE_KINDS[kind].amount?.initial ?? null
  prize.server_id = needsServer(kind) ? (serverOptions.value[0]?.value ?? null) : null
}
watch(serverOptions, ([first]) => {
  for (const prize of state.form.prizes) {
    if (needsServer(prize.kind) && prize.server_id === null) prize.server_id = first?.value ?? null
  }
})

const checkDrawAt = (value: string) => {
  const minutes = (new Date(value).getTime() - Date.now()) / 60_000
  if (Number.isNaN(minutes)) return '请填写开奖时间'
  return minutes < 1 || minutes > 90 * 24 * 60 ? '必须在 1 分钟之后、90 天之内' : ''
}
const checkTitle = (value: string) => (value.trim() ? maxLength(40)(value) : '请填写标题')
const checkName = (value: string) => (value.trim() ? maxLength(40)(value) : '请填写奖品名称')

async function save() {
  if (await state.save()) await router.replace(`/lotteries/${createdId}`)
}
</script>

<template>
  <main class="page">
    <h1 class="page__title">发起抽奖</h1>

    <AppForm
      :dirty="state.dirty"
      :saving="state.saving"
      save-label="发到群里"
      @save="save"
      @reset="state.reset()"
    >
      <AppSection>
        <TextField v-model="state.form.title" label="标题" placeholder="例如：新年抽奖" :validate="checkTitle" />
        <TextField
          v-model="state.form.description"
          label="说明（可不填）"
          :rows="3"
          :validate="maxLength(300)"
        />
      </AppSection>

      <AppSection
        v-for="(prize, index) in state.form.prizes"
        :key="index"
        :title="state.form.prizes.length > 1 ? `奖品 ${index + 1}` : '奖品'"
        :footer="prize.kind === 'custom' ? '程序只负责抽人并通知双方，请您自己把奖品交给中奖者。' : undefined"
      >
        <SelectField
          :model-value="prize.kind"
          label="类型"
          :options="kindOptions"
          @update:model-value="changeKind(prize, $event)"
        />
        <TextField v-if="prize.kind === 'custom'" v-model="prize.name" label="奖品名称" :validate="checkName" />
        <SelectField
          v-if="needsServer(prize.kind)"
          v-model="prize.server_id"
          label="媒体服务器"
          :options="serverOptions"
          stacked
        />
        <NumberField
          v-if="PRIZE_KINDS[prize.kind].amount"
          v-model="prize.amount"
          :label="PRIZE_KINDS[prize.kind].amount!.label"
          :unit="PRIZE_KINDS[prize.kind].amount!.unit"
          :min="PRIZE_KINDS[prize.kind].amount!.min"
          :max="PRIZE_KINDS[prize.kind].amount!.max"
        />
        <NumberField v-model="prize.quantity" label="份数" note="每人最多中一份" unit="份" :min="1" :max="50" />
        <AppCell
          v-if="state.form.prizes.length > 1"
          action
          tone="danger"
          title="删除这个奖品"
          @click="state.form.prizes.splice(index, 1)"
        />
      </AppSection>
      <AppSection v-if="state.form.prizes.length < MAX_PRIZES" footer="先抽排在前面的奖品，所有奖品合计最多 50 份。">
        <AppCell action tone="accent" title="添加奖品" @click="state.form.prizes.push(createPrize())" />
      </AppSection>

      <AppSection title="参加与开奖" footer="开奖前退群、被禁言或不再符合资格的人不会中奖。">
        <SelectField
          v-model="audience"
          label="谁可以参加"
          :options="AUDIENCES"
          :disabled="isAccountOnly"
          :note="isAccountOnly ? '奖品包含延长有效期或流量包，只能由有媒体账号的成员参加' : undefined"
          stacked
        />
        <TextField v-model="state.form.draw_at" label="开奖时间" type="datetime-local" :validate="checkDrawAt" />
        <NumberField
          v-model="state.form.max_entrants"
          label="满多少人提前开奖"
          note="0 表示只按时间开奖"
          unit="人"
          :min="0"
          :max="100000"
        />
      </AppSection>
    </AppForm>
  </main>
</template>
