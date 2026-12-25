<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    verification_timeout_minutes: s.verification_timeout_minutes,
    welcome_message_keep_minutes: s.welcome_message_keep_minutes,
    account_delete_grace_days: s.account_delete_grace_days,
    account_renew_advance_days: s.account_renew_advance_days,
    request_expire_days: s.request_expire_days,
  }),
  (form) => call('post', '/api/settings/system/policy', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection title="群组成员">
      <SystemSwitch
        setting="enable_verification"
        title="入群验证"
        subtitle="新成员需要在私聊中完成人机验证，超时未完成会被移出群组"
      />
      <NumberField
        v-if="system.enable_verification"
        v-model="state.form.verification_timeout_minutes"
        label="验证时限"
        unit="分钟"
        :min="1"
      />
      <NumberField
        v-if="system.enable_verification"
        v-model="state.form.welcome_message_keep_minutes"
        label="欢迎消息保留"
        note="通过验证后，群里的欢迎消息多久后删除；填 0 则一直保留"
        unit="分钟"
        :min="0"
        :max="1440"
      />
      <SystemSwitch
        setting="enable_cleanup_inactive_users"
        title="清理已退群的用户"
        subtitle="定时删除已不在群内的用户的媒体账号和数据"
      />
    </AppSection>

    <AppSection title="账号与求片期限">
      <NumberField
        v-model="state.form.account_renew_advance_days"
        label="提前续期"
        note="账号到期前多少天内可以续期"
        unit="天"
        :min="0"
      />
      <NumberField
        v-model="state.form.account_delete_grace_days"
        label="过期后保留"
        note="账号过期封禁后，再过多少天删除"
        unit="天"
        :min="0"
      />
      <NumberField
        v-model="state.form.request_expire_days"
        label="求片审核期限"
        note="超过期限未审核的求片会自动取消并退还积分"
        unit="天"
        :min="1"
      />
    </AppSection>
  </AppForm>
</template>
