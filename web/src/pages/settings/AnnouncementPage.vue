<script setup lang="ts">
import { reactive, ref } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { chooseDialog, showResult } from '@/lib/feedback'
import { useForm } from '@/lib/form'
import { formatDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'

const current = createResource(async () => (await call('get', '/api/miniapp/service_status')).announcement)
const loaded = ref(false)
void current.load().then(() => (loaded.value = !current.error.value))

const EMPTY = { text: '', ends_at: '', notify_group: true }
const state = reactive(
  useForm({ ...EMPTY }, async (form) => {
    const result = await call('put', '/api/miniapp/admin/announcement', {
      body: { ...form, ends_at: form.ends_at ? new Date(form.ends_at).toISOString() : null },
    })
    void current.load()
    showResult(result.message, '公告已发布')
  }),
)
async function publish() {
  if (await state.save()) state.reset({ ...EMPTY })
}

const { busy, run } = useAction()
const end = () =>
  run('end', async () => {
    const choice = await chooseDialog({
      title: '结束公告？',
      message: '小程序首页不再显示这条公告。',
      choices: [
        { id: 'notify', label: '结束，并在群里告知', kind: 'primary' },
        { id: 'silent', label: '只结束公告', kind: 'plain' },
      ],
    })
    if (!choice) return
    const result = await call('delete', '/api/miniapp/admin/announcement', {
      query: { notify_group: choice === 'notify' },
    })
    void current.load()
    showResult(result.message, '公告已结束')
  })

const checkText = (value: string) => (value.length > 500 ? `最多 500 个字，现在有 ${value.length} 个` : '')
const checkEnd = (value: string) =>
  value && new Date(value).getTime() <= Date.now() ? '预计结束时间需要晚于现在' : ''
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" save-label="发布公告" @save="publish" @reset="state.reset()">
    <AppSection title="当前公告">
      <StateView
        v-if="!current.data.value"
        :loading="!loaded && current.loading.value"
        :error="current.error.value"
        empty="没有公告"
        @retry="current.load"
      />
      <template v-else>
        <div class="current">
          <p class="prewrap">{{ current.data.value.text }}</p>
          <p class="current__time">
            {{ formatDateTime(current.data.value.published_at) }} 发布<template v-if="current.data.value.ends_at">
              · 预计 {{ formatDateTime(current.data.value.ends_at) }} 结束</template
            >
          </p>
        </div>
        <AppCell action tone="danger" title="结束公告" :busy="busy !== null" @click="end" />
      </template>
    </AppSection>

    <AppSection
      :title="current.data.value ? '发布新公告（会替换当前公告）' : '发布公告'"
      footer="公告显示在小程序首页，到预计结束时间后自动隐藏。发送到哪个群或话题，可以在「通知路由」里修改。"
    >
      <TextField
        v-model="state.form.text"
        label="内容"
        :rows="4"
        placeholder="例如：今晚 22:00 升级存储，预计 1 小时，期间无法播放"
        required
        :validate="checkText"
      />
      <TextField
        v-model="state.form.ends_at"
        type="datetime-local"
        label="预计结束（可不填）"
        :validate="checkEnd"
      />
      <SwitchCell v-model="state.form.notify_group" title="同时发送到群组" />
    </AppSection>
  </AppForm>
</template>

<style scoped>
.current {
  padding: 12px var(--cell-x);
}

.current__time {
  margin-top: 6px;
  color: var(--muted);
  font-size: 0.8125rem;
}
</style>
