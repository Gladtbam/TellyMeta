<script setup lang="ts">
import { computed, watch } from 'vue'
import { call, type ResponseOf } from '@/api/client'
import type { GamesConfig } from '@/api/types'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import ChipGroup from '@/components/ChipGroup.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { showResult } from '@/lib/feedback'
import { mergeChanges, useForm } from '@/lib/form'
import { checkIdList, formatPercent, parseIdList } from '@/lib/format'
import { serverKind } from '@/lib/server'
import { settings } from '@/stores/settings'

type Config = ResponseOf<'/api/settings/system/games', 'get'>

const props = defineProps<{
  config: Config
  submit: (config: GamesConfig) => Promise<string | null | undefined>
}>()

function toForm(config: Config) {
  const { enable_chat_drop_games: _enabled, status: _status, allowed_topic_ids, quiz_server_ids, ...rest } = config
  return {
    ...rest,
    topics: (allowed_topic_ids ?? []).join(', '),
    quizServers: [...(quiz_server_ids ?? [])],
  }
}

const state = useForm(toForm(props.config), async (edited, saved) => {
  const latest = toForm(await call('get', '/api/settings/system/games'))
  const { topics, quizServers, ...form } = mergeChanges(edited, saved, latest)
  const message = await props.submit({
    ...form,
    allowed_topic_ids: parseIdList(topics),
    quiz_server_ids: quizServers,
  })
  showResult(message, '已保存')
})
watch(
  () => props.config,
  (next) => {
    if (!state.dirty) state.reset(toForm(next))
  },
)

const mediaServers = computed(() =>
  (settings.servers.data.value ?? [])
    .filter((server) => serverKind(server.server_type) === 'media')
    .map((server) => ({ value: server.id, label: server.name })),
)

/** 将权重换算为在已开启项目中的占比，便于判断实际概率。 */
function shares(items: { enabled: boolean; weight: number | null }[]) {
  const total = items.reduce((sum, item) => sum + (item.enabled ? (item.weight ?? 0) : 0), 0)
  return items.map((item) =>
    item.enabled && total > 0 ? `约占 ${formatPercent(Math.round(((item.weight ?? 0) / total) * 100))}` : '',
  )
}
const gameShares = computed(() => {
  const f = state.form
  const [chest, quiz, bomb, sudoku] = shares([
    { enabled: f.chest_enabled, weight: f.chest_weight },
    { enabled: f.quiz_enabled, weight: f.quiz_weight },
    { enabled: f.bomb_enabled, weight: f.bomb_weight },
    { enabled: f.sudoku_enabled && props.config.status.sudoku_webapp_configured, weight: f.sudoku_weight },
  ])
  return { chest, quiz, bomb, sudoku }
})

/** 各名次在设置范围内能得到的积分，与后端 `build_reward_options` 的规则一致。 */
const pointsNote = computed(() => {
  const { reward_points_min: min, reward_points_max: max } = state.form
  if (!min || !max || max < min) return undefined
  if (max === min) return `所有名次都得 ${min} 积分。`
  const range = (low: number, high: number) => (low === high ? `${low}` : `${low}～${high}`)
  return [
    `第一名 ${range(Math.ceil((min + max) / 2), max)}`,
    `宝箱、数独第二名和数字炸弹超时 ${range(min, max)}`,
    `数独第三名及以后 ${range(min, Math.floor((min + max) / 2))}`,
    `数字炸弹参与奖 ${min}`,
  ].join('，')
})

const rewardNote = computed(() => {
  const { points_master_enabled, traffic_master_enabled } = props.config.status
  const blocked = [!points_master_enabled && '积分体系', !traffic_master_enabled && '流量采集'].filter(Boolean)
  return blocked.length
    ? `${blocked.join('和')}已关闭，对应的奖励不会发放。`
    : '抽奖时会跳过用户用不上的奖励，例如没有媒体账号的用户不会抽到延长有效期。'
})
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection title="掉落规则" footer="同一人连续发言、单字消息、刷屏消息，以及「指令与消息名单」中不计积分的消息，不计入条数。">
      <NumberField
        v-model="state.form.min_messages"
        label="开始掉落"
        note="上次掉落后至少要有这么多条消息"
        unit="条"
        :min="1"
        :max="5000"
      />
      <NumberField
        v-model="state.form.trigger_probability"
        label="每条消息的掉落概率"
        note="0.01–1，达到上面的条数后开始计算"
        :min="0.01"
        :max="1"
        step="any"
      />
      <NumberField
        v-model="state.form.max_messages"
        label="必定掉落"
        note="达到这么多条消息时一定掉落"
        unit="条"
        :min="1"
        :max="5000"
      />
      <NumberField v-model="state.form.cooldown_minutes" label="冷却时间" unit="分钟" :min="0" :max="1440" />
      <NumberField
        v-model="state.form.min_active_users"
        label="最少发言人数"
        note="期间至少有这么多人发言才会掉落"
        unit="人"
        :min="1"
        :max="100"
      />
      <NumberField
        v-model="state.form.daily_award_limit"
        label="每人每天获奖上限"
        unit="次"
        :min="1"
        :max="100"
      />
      <SwitchCell v-model="state.form.allow_admin_participate" title="管理员可以领奖" />
      <TextField
        v-model="state.form.topics"
        label="只在这些话题掉落"
        note="填写话题 ID，用逗号分隔。留空表示不限，在触发的话题里掉落。"
        placeholder="不限"
        :validate="checkIdList"
      />
    </AppSection>

    <AppSection
      title="进行中的卡片"
      footer="避免小游戏被聊天刷走。群里始终只有一张卡片，移动时不会再次提醒成员；填 0 则固定在原处。"
    >
      <NumberField
        v-model="state.form.card_follow_messages"
        label="移到底部"
        note="卡片下面每多这么多条消息时"
        unit="条"
        :min="0"
        :max="200"
      />
    </AppSection>

    <AppSection title="拼手气宝箱">
      <SwitchCell v-model="state.form.chest_enabled" title="开启" />
      <template v-if="state.form.chest_enabled">
        <NumberField v-model="state.form.chest_weight" label="出现权重" :note="gameShares.chest" :min="0" :max="1000" />
        <NumberField v-model="state.form.chest_duration_seconds" label="限时" unit="秒" :min="15" :max="1800" />
        <NumberField v-model="state.form.chest_slots" label="份数" :min="1" :max="100" />
      </template>
    </AppSection>

    <AppSection title="影视竞猜">
      <SwitchCell v-model="state.form.quiz_enabled" title="开启" />
      <template v-if="state.form.quiz_enabled">
        <NumberField v-model="state.form.quiz_weight" label="出现权重" :note="gameShares.quiz" :min="0" :max="1000" />
        <NumberField v-model="state.form.quiz_duration_seconds" label="限时" unit="秒" :min="30" :max="1800" />
        <NumberField v-model="state.form.quiz_max_attempts" label="每人可猜" unit="次" :min="1" :max="50" />
        <ChipGroup
          v-if="mediaServers.length"
          v-model="state.form.quizServers"
          label="出题服务器（都不选表示全部，自动排除 NSFW）"
          :options="mediaServers"
        />
      </template>
    </AppSection>

    <AppSection title="数字炸弹">
      <SwitchCell v-model="state.form.bomb_enabled" title="开启" />
      <template v-if="state.form.bomb_enabled">
        <NumberField v-model="state.form.bomb_weight" label="出现权重" :note="gameShares.bomb" :min="0" :max="1000" />
        <NumberField v-model="state.form.bomb_duration_seconds" label="限时" unit="秒" :min="20" :max="1800" />
        <NumberField v-model="state.form.bomb_max_number" label="最大数字" :min="10" :max="10000" />
        <SwitchCell v-model="state.form.bomb_participation_reward" title="给其他安全参与者发参与奖" />
      </template>
    </AppSection>

    <AppSection
      title="数独挑战"
      :footer="
        config.status.sudoku_webapp_configured
          ? undefined
          : '还没有配置 telegram_webapp_url，数独不会出现；这里的设置会保留。'
      "
    >
      <SwitchCell v-model="state.form.sudoku_enabled" title="开启" />
      <template v-if="state.form.sudoku_enabled">
        <NumberField
          v-model="state.form.sudoku_weight"
          label="出现权重"
          :note="gameShares.sudoku"
          :min="0"
          :max="1000"
        />
        <NumberField v-model="state.form.sudoku_duration_seconds" label="限时" unit="秒" :min="60" :max="3600" />
        <SelectField
          v-model="state.form.sudoku_difficulty"
          label="难度"
          :options="[
            { value: 'easy', label: '简单' },
            { value: 'medium', label: '中等' },
            { value: 'hard', label: '困难' },
          ]"
        />
        <NumberField v-model="state.form.sudoku_max_winners" label="获奖名额" unit="人" :min="1" :max="20" />
        <NumberField
          v-model="state.form.sudoku_min_solve_seconds"
          label="最短用时"
          note="比这更快的提交视为作弊"
          unit="秒"
          :min="1"
          :max="300"
        />
      </template>
    </AppSection>

    <AppSection title="奖励" :footer="rewardNote">
      <SwitchCell v-model="state.form.reward_points_enabled" title="积分" />
      <template v-if="state.form.reward_points_enabled">
        <NumberField v-model="state.form.reward_points_weight" label="权重" :min="0" :max="1000" />
        <NumberField v-model="state.form.reward_points_min" label="最少" unit="积分" :min="1" :max="100000" />
        <NumberField
          v-model="state.form.reward_points_max"
          label="最多"
          :note="pointsNote"
          unit="积分"
          :min="1"
          :max="100000"
        />
      </template>
      <SwitchCell v-model="state.form.reward_traffic_enabled" title="流量包" subtitle="仅当期有效，重置时清零" />
      <template v-if="state.form.reward_traffic_enabled">
        <NumberField v-model="state.form.reward_traffic_weight" label="权重" :min="0" :max="1000" />
        <NumberField
          v-model="state.form.reward_traffic_ratio"
          label="容量比例"
          note="相对于服务器上一个流量包的容量。数独第三名及以后得 75%，数字炸弹参与奖得 50%"
          :min="0.05"
          :max="5"
          step="any"
        />
      </template>
      <SwitchCell v-model="state.form.reward_extend_enabled" title="延长账号有效期" />
      <template v-if="state.form.reward_extend_enabled">
        <NumberField v-model="state.form.reward_extend_weight" label="权重" :min="0" :max="1000" />
        <NumberField v-model="state.form.reward_extend_days" label="天数" unit="天" :min="1" :max="365" />
      </template>
      <SwitchCell v-model="state.form.reward_code_signup_enabled" title="注册码" subtitle="通过私聊发送" />
      <NumberField
        v-if="state.form.reward_code_signup_enabled"
        v-model="state.form.reward_code_signup_weight"
        label="权重"
        :min="0"
        :max="1000"
      />
      <SwitchCell v-model="state.form.reward_code_renew_enabled" title="续期码" subtitle="通过私聊发送" />
      <NumberField
        v-if="state.form.reward_code_renew_enabled"
        v-model="state.form.reward_code_renew_weight"
        label="权重"
        :min="0"
        :max="1000"
      />
    </AppSection>
  </AppForm>
</template>
