<script setup lang="ts">
import { computed } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import ChipGroup from '@/components/ChipGroup.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import TextField from '@/components/TextField.vue'
import { formatDiscountRate, localInputToTimestamp, timestampToLocalInput } from '@/lib/format'
import { countLines } from '@/lib/groupFilter'
import { useSystem, useSystemForm } from '@/stores/settings'

const DISCOUNT_SCOPES = [
  { value: 'points_discount_apply_register', label: '注册' },
  { value: 'points_discount_apply_renew', label: '续期（含自动）' },
  { value: 'points_discount_apply_generate_code', label: '生成激活码' },
  { value: 'points_discount_apply_request', label: '按比例计价的求片' },
  { value: 'points_discount_apply_rename', label: '按比例计价的改名' },
  { value: 'points_discount_apply_traffic_pack', label: '按比例计价的流量包' },
] as const
type DiscountScope = (typeof DISCOUNT_SCOPES)[number]['value']

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    points_renew_mode: s.points_renew_mode,
    points_renew_fixed: s.points_renew_fixed,
    points_renew_min: s.points_renew_min,
    points_renew_max: s.points_renew_max,
    points_checkin_min: s.points_checkin_min,
    points_checkin_max: s.points_checkin_max,
    points_checkin_consecutive_bonus: s.points_checkin_consecutive_bonus,
    points_checkin_lucky_interval: s.points_checkin_lucky_interval,
    points_message_mode: s.points_message_mode,
    points_message_pool: s.points_message_pool,
    points_message_pool_per_speaker: s.points_message_pool_per_speaker,
    points_message_daily_cap: s.points_message_daily_cap,
    points_message_interval_seconds: s.points_message_interval_seconds,
    points_spam_threshold: s.points_spam_threshold,
    points_discount_enabled: s.points_discount_enabled,
    points_discount_rate: s.points_discount_rate,
    points_discount_start_at: timestampToLocalInput(s.points_discount_start_at),
    points_discount_end_at: timestampToLocalInput(s.points_discount_end_at),
    points_discount_pin_announcement: s.points_discount_pin_announcement,
    points_discount_pin_notify: s.points_discount_pin_notify,
    scopes: DISCOUNT_SCOPES.map((scope) => scope.value).filter((key) => s[key]) as DiscountScope[],
  }),
  ({ scopes, ...form }) =>
    call('post', '/api/settings/system/points', {
      body: {
        ...form,
        points_discount_start_at: localInputToTimestamp(form.points_discount_start_at),
        points_discount_end_at: localInputToTimestamp(form.points_discount_end_at),
        points_discount_apply_register: scopes.includes('points_discount_apply_register'),
        points_discount_apply_renew: scopes.includes('points_discount_apply_renew'),
        points_discount_apply_generate_code: scopes.includes('points_discount_apply_generate_code'),
        points_discount_apply_request: scopes.includes('points_discount_apply_request'),
        points_discount_apply_rename: scopes.includes('points_discount_apply_rename'),
        points_discount_apply_traffic_pack: scopes.includes('points_discount_apply_traffic_pack'),
      },
    }),
)

const poolExample = computed(() => {
  const { points_message_pool: base, points_message_pool_per_speaker: perSpeaker } = state.form
  return `按当次发言的人数计算，例如 50 人发言时，总量为 ${(base ?? 0) + (perSpeaker ?? 0) * 50} 积分`
})

const discountStatus = computed(() => {
  if (!state.form.points_discount_enabled) return '未开启'
  const label = formatDiscountRate(state.form.points_discount_rate)
  if (state.dirty) return `${label}，保存后按起止时间生效`
  if (system.value.points_discount_active) return `${label}，进行中`
  return system.value.points_discount_scheduled ? `${label}，尚未开始` : `${label}，已结束`
})
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="关闭后，获取、使用和扣除积分全部停用；已有积分和下面的设置都会保留。">
      <SystemSwitch setting="enable_points" title="积分体系" />
    </AppSection>

    <template v-if="system.enable_points">
      <AppSection title="获取积分">
        <SystemSwitch setting="enable_points_checkin" title="每日签到" subtitle="发送 /checkin 领取积分" />
        <template v-if="system.enable_points_checkin">
          <NumberField
            v-model="state.form.points_checkin_min"
            label="签到最少获得"
            note="可以填负数，抽到时扣分，最多扣到 0"
            unit="积分"
          />
          <NumberField v-model="state.form.points_checkin_max" label="签到最多获得" unit="积分" />
          <NumberField
            v-model="state.form.points_checkin_consecutive_bonus"
            label="连续签到加成"
            unit="积分"
            :min="0"
          />
          <NumberField
            v-model="state.form.points_checkin_lucky_interval"
            label="幸运签到周期"
            note="每连续签到这么多天触发一次，不会扣分；0 表示关闭"
            unit="天"
            :min="0"
          />
        </template>
        <SystemSwitch setting="enable_points_chat" title="群聊发言" subtitle="统计每天的发言，定时结算为积分；BOT服务重启前会在群里说明，启动后自动删除" />
        <template v-if="system.enable_points_chat">
          <SelectField
            v-model="state.form.points_message_mode"
            label="发言积分算法"
            :options="[
              { value: 'count', label: '每条发言 1 分' },
              { value: 'share', label: '限定总量，按发言占比分' },
            ]"
            stacked
          />
          <template v-if="state.form.points_message_mode === 'share'">
            <NumberField
              v-model="state.form.points_message_pool"
              label="基础总量"
              note="全群发言条数不超过总量时，仍是每条 1 分；超过后按占比分，不足 1 分的按 1 分算"
              unit="积分"
              :min="1"
            />
            <NumberField
              v-model="state.form.points_message_pool_per_speaker"
              label="每多一人发言增加"
              :note="poolExample"
              unit="积分"
              :min="0"
            />
          </template>
          <NumberField
            v-model="state.form.points_message_daily_cap"
            label="每次结算上限"
            note="每人每次结算最多获得的积分"
            unit="积分"
            :min="0"
          />
          <NumberField
            v-model="state.form.points_message_interval_seconds"
            label="计分间隔"
            note="每人每隔这么久最多计 1 条发言，0 表示不限制"
            unit="秒"
            :min="0"
            :max="86400"
          />
          <AppCell
            to="/settings/group-filter"
            title="不计积分的消息"
            :value="`${countLines(system.unscored_messages)} 条`"
          />
        </template>
      </AppSection>

      <AppSection title="使用积分">
        <SystemSwitch
          setting="enable_points_register"
          title="注册账号"
          subtitle="关闭后，默认注册模式只能使用注册码"
        />
        <SystemSwitch setting="enable_points_renew" title="续期账号" subtitle="不影响使用续期码" />
        <SystemSwitch
          setting="enable_points_request"
          title="求片"
          subtitle="关闭后只有免费求片可用，已预留的积分仍会退还"
        />
        <SystemSwitch
          setting="enable_points_rename"
          title="修改用户名"
          subtitle="关闭后只有免费改名可用"
        />
        <SystemSwitch setting="enable_points_generate_code" title="生成激活码" />
        <SystemSwitch
          setting="enable_points_traffic_pack"
          title="兑换流量包"
          subtitle="还需要开启流量采集，并在服务器上允许兑换"
        />
      </AppSection>

      <AppSection
        title="续期与注册价格"
        footer="求片、改名和流量包的价格在各媒体服务器的「功能」里单独设置。"
      >
        <SelectField
          v-model="state.form.points_renew_mode"
          label="计价方式"
          :options="[
            { value: 'median', label: '按活跃用户积分中位数' },
            { value: 'fixed', label: '固定价格' },
          ]"
          stacked
        />
        <NumberField
          v-if="state.form.points_renew_mode === 'fixed'"
          v-model="state.form.points_renew_fixed"
          label="固定价格"
          unit="积分"
          :min="0"
        />
        <template v-else>
          <NumberField v-model="state.form.points_renew_min" label="最低价格" unit="积分" :min="0" />
          <NumberField v-model="state.form.points_renew_max" label="最高价格" unit="积分" :min="0" />
        </template>
      </AppSection>

      <AppSection title="限时折扣">
        <SwitchCell v-model="state.form.points_discount_enabled" title="开启折扣" :subtitle="discountStatus" />
        <template v-if="state.form.points_discount_enabled">
          <NumberField
            v-model="state.form.points_discount_rate"
            label="折扣系数"
            :note="`0.8 表示 8 折，当前为 ${formatDiscountRate(state.form.points_discount_rate)}`"
            :min="0.01"
            :max="0.99"
            :step="0.01"
          />
          <TextField
            v-model="state.form.points_discount_start_at"
            type="datetime-local"
            label="开始时间"
            note="留空表示立即开始"
          />
          <TextField
            v-model="state.form.points_discount_end_at"
            type="datetime-local"
            label="结束时间"
            required
          />
          <ChipGroup v-model="state.form.scopes" label="适用于" :options="[...DISCOUNT_SCOPES]" />
          <SwitchCell
            v-model="state.form.points_discount_pin_announcement"
            title="在主群置顶公告"
            subtitle="修改折扣时自动更新，结束或关闭后自动取消置顶"
          />
          <SwitchCell
            v-if="state.form.points_discount_pin_announcement"
            v-model="state.form.points_discount_pin_notify"
            title="置顶时通知所有成员"
            subtitle="静音了本群的人也会收到提醒；更新和取消置顶时不通知"
          />
        </template>
      </AppSection>

      <AppSection title="扣除积分" footer="无论是否扣分，成员被警告后，尚未结算的发言都会清零，之后重新累计。">
        <SystemSwitch setting="enable_points_spam" title="刷屏时扣分" subtitle="关闭后只警告，不扣已有积分" />
        <SystemSwitch
          setting="enable_points_warn"
          title="被警告时扣分"
          subtitle="包括管理员警告和违反指令与消息名单；关闭后只增加警告次数"
        />
      </AppSection>
    </template>

    <AppSection title="刷屏检测" footer="不受积分体系开关影响。">
      <NumberField
        v-model="state.form.points_spam_threshold"
        label="连续发言上限"
        note="同一人连续发言超过这个条数时警告，0 表示不检测"
        unit="条"
        :min="0"
      />
    </AppSection>
  </AppForm>
</template>
