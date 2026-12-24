<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { call } from '@/api/client'
import type { MediaIssueKind } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import IssueCard from '@/components/IssueCard.vue'
import SelectField from '@/components/SelectField.vue'
import StateView from '@/components/StateView.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { showResult } from '@/lib/feedback'
import { findInvalidControl } from '@/lib/form'
import { ISSUE_KINDS } from '@/lib/issues'
import { createResource } from '@/lib/resource'
import { me } from '@/stores/me'

const { data: issues, error, loading, load } = createResource(() => call('get', '/api/miniapp/issues'))
void load()

const servers = computed(
  () =>
    me.data.value?.media_accounts.map((account) => ({
      value: account.server_id,
      label: `${account.server_name}（${account.server_type}）`,
    })) ?? [],
)
const kinds = Object.entries(ISSUE_KINDS).map(([value, label]) => ({ value: value as MediaIssueKind, label }))

const { server, title } = useRoute().query
const form = reactive({
  server_id: Number(server) || null,
  kind: 'subtitle' as MediaIssueKind,
  title: String(title ?? ''),
  detail: '',
})
const open = ref(false)
function openForm() {
  if (!servers.value.some(({ value }) => value === form.server_id)) {
    form.server_id = servers.value[0]?.value ?? null
  }
  open.value = true
}
void (me.data.value ? Promise.resolve() : me.load()).then(() => {
  // 从账号或设备页进入时直接打开表单
  if (server && servers.value.length) openForm()
})

const fields = ref<HTMLElement | null>(null)
const { busy, run } = useAction()
const submit = () =>
  run('submit', async () => {
    const invalid = fields.value && findInvalidControl(fields.value)
    if (invalid || form.server_id === null) return invalid?.focus()
    const result = await call('post', '/api/miniapp/issues', { body: { ...form, server_id: form.server_id } })
    open.value = false
    Object.assign(form, { title: '', detail: '' })
    void load()
    showResult(result.message, '已提交')
  })
const maxLength = (limit: number) => (value: string) =>
  value.length > limit ? `最多 ${limit} 个字，现在有 ${value.length} 个` : ''
</script>

<template>
  <main class="page">
    <h1 class="page__title">片源报错</h1>
    <p class="page__lead">字幕缺失、音画不同步等问题可以在这里告诉管理员，处理后会通知您。</p>

    <AppSection v-if="servers.length">
      <AppCell action tone="accent" title="报告问题" @click="openForm" />
    </AppSection>
    <AppSection title="我提交的">
      <StateView v-if="!issues?.length" :loading="loading" :error="error" empty="还没有提交过问题" @retry="load" />
      <IssueCard v-for="issue in issues" :key="issue.id" :issue="issue" />
    </AppSection>

    <BottomSheet v-model="open" title="报告片源问题">
      <div ref="fields">
        <AppSection>
          <SelectField v-if="servers.length > 1" v-model="form.server_id" label="服务器" :options="servers" />
          <SelectField v-model="form.kind" label="问题" :options="kinds" />
          <TextField
            v-model="form.title"
            label="影片"
            placeholder="片名；剧集请写明第几季第几集"
            required
            :validate="maxLength(200)"
          />
          <TextField
            v-model="form.detail"
            label="说明"
            :rows="3"
            placeholder="例如：从 12 分钟开始没有字幕"
            :validate="maxLength(500)"
          />
        </AppSection>
      </div>
      <template #footer>
        <button type="button" class="button" :disabled="busy !== null" @click="submit">
          {{ busy ? '正在提交…' : '提交' }}
        </button>
      </template>
    </BottomSheet>
  </main>
</template>
