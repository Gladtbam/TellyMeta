<script setup lang="ts">
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import SelectField from '@/components/SelectField.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import TextField from '@/components/TextField.vue'
import { WEEKDAYS } from '@/lib/leaderboards'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    schedule_watch_time_leaderboard_weekday: s.schedule_watch_time_leaderboard_weekday,
    schedule_watch_time_leaderboard_time: s.schedule_watch_time_leaderboard_time,
  }),
  (form) => call('post', '/api/settings/system/leaderboards', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      footer="群成员可以查看积分、签到和小游戏榜的前 20 名，以及自己的名次。积分、签到或小游戏关闭时，对应的榜单也不显示。"
    >
      <SystemSwitch setting="enable_leaderboards" title="小程序榜单页" />
    </AppSection>

    <AppSection
      title="观看时长榜"
      footer="开启后，群成员能看到上榜的人看了多久。每周还会在群里公布最近 7 天的前 10 名；只想放在小程序里时，把通知路由设为「不发送」即可。"
    >
      <SystemSwitch
        setting="enable_watch_time_leaderboard"
        title="公开观看时长"
        :subtitle="system.enable_watch_time ? undefined : '需要先开启播放时长统计'"
        :disabled="!system.enable_watch_time"
      />
      <template v-if="system.enable_watch_time && system.enable_watch_time_leaderboard">
        <SelectField
          v-model="state.form.schedule_watch_time_leaderboard_weekday"
          label="每周公布"
          :options="WEEKDAYS.map((label, value) => ({ value, label }))"
        />
        <TextField
          v-model="state.form.schedule_watch_time_leaderboard_time"
          type="time"
          label="公布时间"
          inline
          required
        />
        <AppCell to="/settings/routes" title="发送到哪里" value="通知路由" />
      </template>
    </AppSection>
  </AppForm>
</template>
