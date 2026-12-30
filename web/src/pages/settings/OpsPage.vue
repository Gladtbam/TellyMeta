<script setup lang="ts">
import { ref } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import ScheduleSheet from '@/components/ScheduleSheet.vue'
import { describeSchedule } from '@/lib/schedule'
import { useSystemForm } from '@/stores/settings'

interface Task {
  key:
    | 'schedule_ban_expired'
    | 'schedule_delete_banned'
    | 'schedule_cleanup_inactive'
    | 'schedule_settle_scores'
    | 'schedule_cleanup_cache'
    | 'schedule_backup_db'
  label: string
  note?: string
}
const TASKS: Task[] = [
  { key: 'schedule_ban_expired', label: '封禁过期账号', note: '账号到期时会立即处理，这里是防止遗漏的定期检查。' },
  { key: 'schedule_delete_banned', label: '删除封禁到期的账号', note: '到期时会立即处理，这里是防止遗漏的定期检查。' },
  { key: 'schedule_cleanup_inactive', label: '清理已退群的用户', note: '每次都会逐个核对全部用户，不宜过于频繁。' },
  { key: 'schedule_settle_scores', label: '结算发言积分', note: '每次执行都会发放积分并公布积分榜。' },
  { key: 'schedule_cleanup_cache', label: '清理缓存' },
  { key: 'schedule_backup_db', label: '备份数据库', note: '同一天备份多次时，只保留当天最后一份。' },
]

const state = useSystemForm(
  (s) => ({
    schedule_ban_expired: s.schedule_ban_expired,
    schedule_delete_banned: s.schedule_delete_banned,
    schedule_cleanup_inactive: s.schedule_cleanup_inactive,
    schedule_settle_scores: s.schedule_settle_scores,
    schedule_cleanup_cache: s.schedule_cleanup_cache,
    schedule_backup_db: s.schedule_backup_db,
    schedule_request_expire_hours: s.schedule_request_expire_hours,
    schedule_nsfw_retry_minutes: s.schedule_nsfw_retry_minutes,
    db_backup_retention_days: s.db_backup_retention_days,
  }),
  (form) => call('post', '/api/settings/system/ops', { body: form }),
)

const editing = ref(TASKS[0] as Task)
const editorOpen = ref(false)
function edit(task: Task) {
  editing.value = task
  editorOpen.value = true
}
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection title="定时任务" footer="可以选择每天、每周或每月的时间，也可以填写 crontab 表达式。">
      <AppCell v-for="task in TASKS" :key="task.key" action :title="task.label" @click="edit(task)">
        <template #value>
          <template v-if="describeSchedule(state.form[task.key])">{{ describeSchedule(state.form[task.key]) }}</template>
          <code v-else>{{ state.form[task.key] }}</code>
        </template>
      </AppCell>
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
        label="保留备份"
        note="0 表示不自动清理旧备份"
        unit="天"
        :min="0"
      />
    </AppSection>
  </AppForm>
  <ScheduleSheet
    v-model="editorOpen"
    v-model:expression="state.form[editing.key]"
    :title="editing.label"
    :note="editing.note"
  />
</template>
