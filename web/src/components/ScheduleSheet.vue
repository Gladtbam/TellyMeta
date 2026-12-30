<script setup lang="ts">
import { computed, onScopeDispose, reactive, ref, watch } from 'vue'
import { call } from '@/api/client'
import { useAction } from '@/lib/action'
import { findInvalidControl } from '@/lib/form'
import { createResource } from '@/lib/resource'
import { buildSchedule, CRON_WEEKDAYS, parseSchedule, type SimpleSchedule } from '@/lib/schedule'
import AppCell from './AppCell.vue'
import AppSection from './AppSection.vue'
import BottomSheet from './BottomSheet.vue'
import ChipGroup from './ChipGroup.vue'
import SelectField from './SelectField.vue'
import TextField from './TextField.vue'

defineProps<{ title: string; note?: string }>()
const open = defineModel<boolean>({ required: true })
const expression = defineModel<string>('expression', { required: true })

const REPEATS = [
  { value: 'day', label: '每天' },
  { value: 'week', label: '每周' },
  { value: 'month', label: '每月' },
  { value: 'crontab', label: 'crontab 表达式' },
] satisfies { value: SimpleSchedule['repeat'] | 'crontab'; label: string }[]
const DAYS = [
  ...Array.from({ length: 31 }, (_, index) => ({ value: String(index + 1), label: `${index + 1} 日` })),
  { value: 'L', label: '最后一天' },
]
const EXAMPLES = [
  ['0 */6 * * *', '每 6 小时'],
  ['30 4 * * 1-5', '工作日 04:30'],
  ['0 4 1,15 * *', '每月 1、15 日 04:00'],
  ['0 4 L * *', '每月最后一天 04:00'],
] as const

const form = reactive({
  repeat: 'day' as SimpleSchedule['repeat'] | 'crontab',
  time: '04:00',
  weekdays: [1],
  day: '1',
  crontab: '',
})
const current = computed(() =>
  form.repeat === 'crontab' ? form.crontab.trim() : buildSchedule({ ...form, repeat: form.repeat }),
)
/** 改用表达式时从刚才选好的时间开始编辑。 */
function setRepeat(repeat: typeof form.repeat) {
  if (repeat === 'crontab' && current.value) form.crontab = current.value
  form.repeat = repeat
}

const load = (value: string) => call('get', '/api/settings/system/crontab', { query: { expression: value } })
const preview = createResource(async () => (current.value ? load(current.value) : null))
let timer = 0
watch(current, () => {
  window.clearTimeout(timer)
  timer = window.setTimeout(() => void preview.load(), 400)
})
onScopeDispose(() => window.clearTimeout(timer))

watch(open, (isOpen) => {
  if (!isOpen) return
  const simple = parseSchedule(expression.value)
  Object.assign(form, simple ?? { repeat: 'crontab' }, { crontab: expression.value })
  if (!form.weekdays.length) form.weekdays = [1]
  preview.data.value = null
  void preview.load()
})

const root = ref<HTMLFormElement | null>(null)
const { busy, run } = useAction<'apply'>()
const apply = () =>
  run('apply', async () => {
    const invalid = root.value && findInvalidControl(root.value)
    if (invalid || !current.value) return invalid?.focus()
    expression.value = (await load(current.value)).expression
    open.value = false
  })
</script>

<template>
  <BottomSheet v-model="open" :title="title">
    <form ref="root" class="stack" novalidate @submit.prevent="apply">
      <AppSection :footer="note">
        <SelectField :model-value="form.repeat" label="重复" :options="REPEATS" @update:model-value="setRepeat" />
        <TextField
          v-if="form.repeat === 'crontab'"
          v-model="form.crontab"
          label="表达式"
          code
          required
          placeholder="0 4 * * *"
          note="依次为「分 时 日 月 周」，用空格分开"
        />
        <template v-else>
          <ChipGroup v-if="form.repeat === 'week'" v-model="form.weekdays" label="星期" :options="CRON_WEEKDAYS" />
          <SelectField
            v-if="form.repeat === 'month'"
            v-model="form.day"
            label="日期"
            :options="DAYS"
            :note="Number(form.day) > 28 ? '没有这一天的月份不会执行' : undefined"
          />
          <TextField v-model="form.time" type="time" label="时间" inline required />
        </template>
      </AppSection>

      <AppSection
        title="接下来的执行时间"
        :footer="preview.data.value ? `按服务器时区 ${preview.data.value.timezone} 计算` : undefined"
      >
        <p v-if="!current" class="runs runs--empty">
          {{ form.repeat === 'week' ? '请至少选择一天' : '填写后显示' }}
        </p>
        <p v-else-if="preview.error.value" class="runs runs--error" role="alert">{{ preview.error.value }}</p>
        <ul v-else class="runs" :aria-busy="preview.loading.value">
          <li v-for="time in preview.data.value?.next_runs" :key="time">{{ time }}</li>
        </ul>
      </AppSection>

      <AppSection v-if="form.repeat === 'crontab'" title="示例" footer="支持 *、逗号、范围、/ 间隔、英文缩写与 @daily 等简写。">
        <AppCell v-for="[value, label] in EXAMPLES" :key="value" action :title="label" @click="form.crontab = value">
          <template #value><code>{{ value }}</code></template>
        </AppCell>
      </AppSection>
    </form>
    <template #footer>
      <button type="button" class="button" :disabled="!current || !!busy" @click="apply">完成</button>
    </template>
  </BottomSheet>
</template>

<style scoped>
code {
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
}

.runs {
  min-height: calc(5 * 1.625rem + 24px);
  margin: 0;
  padding: 12px var(--cell-x);
  font-variant-numeric: tabular-nums;
  line-height: 1.625rem;
  list-style: none;
}

.runs--empty {
  color: var(--muted);
}

.runs--error {
  color: var(--danger);
}
</style>
