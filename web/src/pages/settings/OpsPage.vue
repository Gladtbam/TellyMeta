<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import ScheduleField from '@/components/ScheduleField.vue'
import { useSystemForm } from '@/stores/settings'

const TASKS = [
  { key: 'ban_expired', label: '封禁过期账号' },
  { key: 'delete_banned', label: '删除封禁到期的账号' },
  { key: 'cleanup_inactive', label: '清理已退群的用户' },
  { key: 'settle_scores', label: '结算发言积分' },
  { key: 'cleanup_cache', label: '清理缓存' },
  { key: 'backup_db', label: '备份数据库' },
] as const

const state = useSystemForm(
  (s) => ({
    schedule_ban_expired_day: s.schedule_ban_expired_day,
    schedule_ban_expired_time: s.schedule_ban_expired_time,
    schedule_delete_banned_day: s.schedule_delete_banned_day,
    schedule_delete_banned_time: s.schedule_delete_banned_time,
    schedule_cleanup_inactive_day: s.schedule_cleanup_inactive_day,
    schedule_cleanup_inactive_time: s.schedule_cleanup_inactive_time,
    schedule_settle_scores_day: s.schedule_settle_scores_day,
    schedule_settle_scores_time: s.schedule_settle_scores_time,
    schedule_cleanup_cache_day: s.schedule_cleanup_cache_day,
    schedule_cleanup_cache_time: s.schedule_cleanup_cache_time,
    schedule_backup_db_day: s.schedule_backup_db_day,
    schedule_backup_db_time: s.schedule_backup_db_time,
    schedule_request_expire_hours: s.schedule_request_expire_hours,
    schedule_nsfw_retry_minutes: s.schedule_nsfw_retry_minutes,
    db_backup_retention_days: s.db_backup_retention_days,
  }),
  (form) => call('post', '/api/settings/system/ops', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection title="每日任务">
      <ScheduleField
        v-for="task in TASKS"
        :key="task.key"
        v-model:day="state.form[`schedule_${task.key}_day`]"
        v-model:time="state.form[`schedule_${task.key}_time`]"
        :label="task.label"
      />
      <template #footer>
        日期使用 cron 写法：<code>*</code> 为每天，<code>*/3</code> 为每 3 天，<code>1,15</code> 为每月 1 日和 15 日。
      </template>
    </AppSection>

    <AppSection title="循环任务">
      <NumberField
        v-model="state.form.schedule_request_expire_hours"
        label="检查超时求片"
        note="每隔多久检查一次"
        unit="小时"
        :min="1"
      />
      <NumberField
        v-model="state.form.schedule_nsfw_retry_minutes"
        label="重试 NSFW 撤权"
        note="关闭 NSFW 时服务器离线的账号，每隔多久重试一次"
        unit="分钟"
        :min="1"
      />
    </AppSection>

    <AppSection title="备份">
      <NumberField
        v-model="state.form.db_backup_retention_days"
        label="保留 SQLite 备份"
        note="0 表示不自动清理旧备份"
        unit="天"
        :min="0"
      />
    </AppSection>
  </AppForm>
</template>
