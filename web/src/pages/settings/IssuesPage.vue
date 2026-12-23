<script setup lang="ts">
import { ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { call } from '@/api/client'
import type { AdminMediaIssue } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import IssueCard from '@/components/IssueCard.vue'
import SegmentedTabs from '@/components/SegmentedTabs.vue'
import StateView from '@/components/StateView.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { showResult } from '@/lib/feedback'
import { createResource } from '@/lib/resource'

const tab = ref<'open' | 'handled'>('open')
const { data: issues, error, loading, load } = createResource(() =>
  call('get', '/api/miniapp/admin/issues', { query: { is_open: tab.value === 'open' } }),
)
watch(
  tab,
  () => {
    issues.value = null
    void load()
  },
  { immediate: true },
)

const selected = ref<AdminMediaIssue | null>(null)
const reply = ref('')
const open = ref(false)
function openIssue(issue: AdminMediaIssue) {
  selected.value = issue
  reply.value = ''
  open.value = true
}

const { busy, run } = useAction()
const handle = (status: 'resolved' | 'declined') =>
  run(status, async () => {
    if (!selected.value) return
    try {
      const result = await call('post', '/api/miniapp/admin/issues/{issue_id}', {
        path: { issue_id: selected.value.id },
        body: { status, reply: reply.value },
      })
      open.value = false
      showResult(result.message, '已处理')
    } finally {
      // 其他管理员可能已经处理，无论成败都以最新状态为准
      void load()
    }
  })
const checkReply = (value: string) => (value.length > 300 ? `最多 300 个字，现在有 ${value.length} 个` : '')
</script>

<template>
  <SegmentedTabs
    v-model="tab"
    label="片源报错"
    :tabs="[
      { id: 'open', label: '待处理' },
      { id: 'handled', label: '已处理' },
    ]"
  />
  <AppSection>
    <StateView
      v-if="!issues?.length"
      :loading="loading"
      :error="error"
      :empty="tab === 'open' ? '没有待处理的问题' : '还没有处理过问题'"
      @retry="load"
    />
    <IssueCard v-for="issue in issues" :key="issue.id" :issue="issue">
      <p class="people">
        <RouterLink class="people__user" :to="`/user/${issue.user_id}`">{{ issue.user_name }}</RouterLink>
        提交<template v-if="issue.handler_name"> · {{ issue.handler_name }} 处理</template>
      </p>
      <template v-if="issue.status === 'open'" #actions>
        <button type="button" class="text-button" @click="openIssue(issue)">处理</button>
      </template>
    </IssueCard>
  </AppSection>

  <BottomSheet v-model="open" :title="selected?.title ?? ''">
    <AppSection footer="处理结果和回复会私聊通知提交人。">
      <TextField v-model="reply" label="回复（可不填）" :rows="3" :validate="checkReply" />
    </AppSection>
    <template #footer>
      <div class="actions">
        <button
          type="button"
          class="button button--plain"
          :disabled="busy !== null || reply.length > 300"
          @click="handle('declined')"
        >
          不处理
        </button>
        <button type="button" class="button" :disabled="busy !== null || reply.length > 300" @click="handle('resolved')">
          已修复
        </button>
      </div>
    </template>
  </BottomSheet>
</template>

<style scoped>
.people {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.people__user {
  color: var(--link);
}

.actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  width: 100%;
}
</style>
