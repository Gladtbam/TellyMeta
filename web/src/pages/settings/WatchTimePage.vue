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
    daily_cap_hours: Number((s.watch_time_daily_cap_seconds / 3600).toFixed(4)) as number | null,
    heartbeat_interval_seconds: s.watch_time_heartbeat_interval_seconds,
    disconnect_grace_seconds: s.watch_time_disconnect_grace_seconds,
  }),
  ({ daily_cap_hours, ...rest }) =>
    call('post', '/api/settings/system/watch-time', {
      body: { ...rest, daily_cap_seconds: Math.round((daily_cap_hours ?? 0) * 3600) },
    }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="关闭后停止新的统计，已有时长会保留。每台服务器还可以在「功能」里单独关闭。">
      <SystemSwitch setting="enable_watch_time" title="统计播放时长" />
    </AppSection>
    <AppSection v-if="system.enable_watch_time" title="统计规则">
      <NumberField
        v-model="state.form.daily_cap_hours"
        label="每日计时上限"
        note="每个账号每天最多计入的时长，0 表示不限"
        unit="小时"
        step="any"
        :min="0"
        :max="24"
      />
    </AppSection>
    <AppSection
      v-if="system.enable_watch_time"
      title="Emby 播放检测"
      footer="Emby 有人播放时才会定时检测。超过断线宽限仍没有新的播放进度，就视为已停止播放。"
    >
      <NumberField
        v-model="state.form.heartbeat_interval_seconds"
        label="检测间隔"
        unit="秒"
        :min="5"
      />
      <NumberField v-model="state.form.disconnect_grace_seconds" label="断线宽限" unit="秒" :min="5" />
    </AppSection>
  </AppForm>
</template>
