<script setup lang="ts">
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import { describeJoinNotice } from '@/lib/joinNotice'
import { describeJoinWelcome } from '@/lib/joinWelcome'
import { describeHumanCheck } from '@/lib/turnstile'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    verification_timeout_minutes: s.verification_timeout_minutes,
    verification_max_failures: s.verification_max_failures,
    newcomer_wait_days: s.newcomer_wait_days,
    account_delete_grace_days: s.account_delete_grace_days,
    account_renew_advance_days: s.account_renew_advance_days,
    request_expire_days: s.request_expire_days,
  }),
  (form) => call('post', '/api/settings/system/policy', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      title="群组成员"
      footer="在 Telegram 群设置中开启「批准新成员」后，申请者通过验证才能入群，没通过的不会在群里留下任何消息。Bot 需要「邀请用户」的管理员权限。"
    >
      <SystemSwitch
        setting="enable_verification"
        title="入群验证"
        subtitle="新成员需要完成人机验证，超时未完成会被移出群组或拒绝申请"
      />
      <AppCell to="/settings/human-check" title="真人验证" :subtitle="describeHumanCheck(system)" />
      <AppCell
        v-if="system.enable_verification"
        to="/settings/join-notice"
        title="入群须知"
        :subtitle="`新成员读完才能通过验证 · ${describeJoinNotice(system)}`"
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
        v-model="state.form.verification_max_failures"
        label="失败多少次后封禁"
        note="连续答错或超时达到次数后自动封禁，通过验证后清零；填 0 则不封禁"
        unit="次"
        :min="0"
        :max="100"
      />
      <NumberField
        v-model="state.form.newcomer_wait_days"
        label="新成员等候期"
        note="入群满多少天后，才能抢红包、开宝箱、打 Boss、开盲盒和参加抽奖；填 0 则不限"
        unit="天"
        :min="0"
        :max="365"
      />
      <SystemSwitch
        setting="enable_alt_detection"
        title="大小号提醒"
        subtitle="不同的人在同一台设备上用过媒体账号时提醒管理员，需要媒体服务器的 Webhook 发送登录或播放事件"
      />
      <AppCell
        to="/settings/join-welcome"
        title="欢迎与新成员禁言"
        :subtitle="describeJoinWelcome(system)"
      />
      <SystemSwitch
        setting="enable_cleanup_inactive_users"
        title="清理已退群的用户"
        subtitle="定时删除已退群或已注销 Telegram 的用户的媒体账号和数据"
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
