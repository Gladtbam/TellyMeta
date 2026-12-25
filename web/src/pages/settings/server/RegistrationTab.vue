<script setup lang="ts">
import { computed } from 'vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import type { ServerForm } from './form'

const MODES = [
  { value: 'default', label: '积分或注册码', hint: '用户使用积分或注册码开通账号。' },
  { value: 'open', label: '免费开放', hint: '所有群成员都可以免费注册。' },
  { value: 'count', label: '限量免费', hint: '名额用完后自动关闭。' },
  { value: 'time', label: '限时免费', hint: '到达截止时间后自动关闭。' },
  { value: 'external', label: '外部验证', hint: '通过外部网站验证后才能注册。' },
  { value: 'close', label: '关闭注册', hint: '不接受新的注册。' },
]

const form = defineModel<ServerForm>({ required: true })
const hint = computed(() => MODES.find((mode) => mode.value === form.value.registration_mode)?.hint)
const canAnnounce = computed(() => ['open', 'count', 'time'].includes(form.value.registration_mode))
</script>

<template>
  <AppSection :footer="hint">
    <SelectField v-model="form.registration_mode" label="注册方式" :options="MODES" />
    <NumberField
      v-if="form.registration_mode === 'count'"
      v-model="form.registration_count_limit"
      label="剩余名额"
      unit="个"
      :min="0"
    />
    <TextField
      v-if="form.registration_mode === 'time'"
      v-model="form.registration_deadline"
      type="datetime-local"
      label="截止时间"
      required
    />
    <template v-if="form.registration_mode === 'external'">
      <TextField
        v-model="form.registration_external_url"
        label="验证地址前缀"
        note="用户填写的验证码会拼接在后面，每个验证码只能注册一次。多个地址用 | 分隔。"
        placeholder="https://example.com/verify?code="
        required
      />
      <TextField
        v-model="form.registration_external_parser"
        label="通过条件（Python 表达式）"
        note="可以使用 response 对象。留空时，返回成功状态码即视为通过。"
        placeholder="response.status_code == 200"
        :rows="2"
        code
      />
    </template>
    <SwitchCell
      v-if="canAnnounce"
      v-model="form.registration_pin_announcement"
      title="在主群置顶公告"
      subtitle="名额或截止时间变化时自动更新，注册关闭后自动取消置顶"
    />
    <SwitchCell
      v-if="canAnnounce && form.registration_pin_announcement"
      v-model="form.registration_pin_notify"
      title="置顶时通知所有成员"
      subtitle="静音了本群的人也会收到提醒；更新和取消置顶时不通知"
    />
  </AppSection>

  <AppSection title="有效期">
    <NumberField v-model="form.registration_expiry_months" label="新账号有效期" unit="个月" :min="1" />
    <NumberField v-model="form.code_expiry_days" label="激活码有效期" unit="天" :min="1" :max="36500" />
  </AppSection>

  <AppSection title="用户协议">
    <TextField
      v-model="form.tos"
      label="协议内容"
      note="注册前和账号页面会显示，留空则不显示。"
      :rows="5"
    />
  </AppSection>
</template>
