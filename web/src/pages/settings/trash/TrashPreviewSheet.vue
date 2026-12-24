<script setup lang="ts">
import { Info, TriangleAlert } from '@lucide/vue'
import { computed, watch } from 'vue'
import { ApiError, call } from '@/api/client'
import type { TrashChange } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { showResult } from '@/lib/feedback'
import { createResource } from '@/lib/resource'

const props = defineProps<{ serverId: number; serverLabel: string }>()
const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ changed: [] }>()
const path = { server_id: props.serverId }

const preview = createResource(() => call('post', '/api/settings/servers/{server_id}/trash/preview', { path }))
watch(open, (isOpen) => {
  if (!isOpen) return
  preview.data.value = null
  void preview.load()
})
const count = computed(() => (preview.data.value?.groups ?? []).reduce((sum, group) => sum + group.changes.length, 0))

const ACTION_LABELS: Record<TrashChange['action'], string> = { add: '新增', update: '更新', remove: '归零' }

const { busy, run } = useAction()
const apply = () =>
  run('apply', async () => {
    const fingerprint = preview.data.value?.fingerprint
    if (!fingerprint) return
    try {
      const result = await call('post', '/api/settings/servers/{server_id}/trash/apply', {
        path,
        body: { fingerprint },
      })
      open.value = false
      showResult(result.message, '已写入')
      emit('changed')
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        void preview.load() // 改动已过期，显示最新内容供重新确认
      } else {
        open.value = false
        emit('changed') // 可能写入了一部分，需要重新读取能否恢复
      }
      throw e
    }
  })
</script>

<template>
  <BottomSheet v-model="open" title="将要写入的改动">
    <StateView
      v-if="!preview.data.value"
      :loading="preview.loading.value"
      :error="preview.error.value"
      @retry="preview.load"
    />
    <template v-else>
      <AppSection v-if="preview.data.value.issues.length || preview.data.value.may_redownload">
        <p v-if="preview.data.value.may_redownload" class="notice notice--info">
          <Info :size="20" aria-hidden="true" />
          <span>写入后，使用这个质量配置的影片可能会重新下载评分更高的版本。恢复配置不会撤回已开始的下载。</span>
        </p>
        <p v-for="issue in preview.data.value.issues" :key="issue" class="notice notice--warn">
          <TriangleAlert :size="20" aria-hidden="true" />
          <span>{{ issue }}</span>
        </p>
      </AppSection>
      <StateView v-if="count === 0" empty="没有需要写入的改动" />
      <AppSection v-for="group in preview.data.value.groups" :key="group.title" :title="group.title">
        <ul class="changes">
          <li v-for="change in group.changes" :key="change.name" class="change">
            <span class="change__head">
              <span class="change__name">{{ change.name }}</span>
              <span class="change__action" :class="`change__action--${change.action}`">
                <template v-if="change.custom">自定义 · </template>{{ ACTION_LABELS[change.action] }}
              </span>
            </span>
            <span v-if="change.before || change.after" class="change__values">
              <template v-if="change.before">
                {{ change.before }}<span class="change__arrow" role="img" aria-label="改为">→</span>
              </template>
              <span class="change__after">{{ change.after }}</span>
            </span>
          </li>
        </ul>
      </AppSection>
    </template>
    <template v-if="count > 0" #footer>
      <button type="button" class="button" :disabled="busy !== null || preview.loading.value" @click="apply">
        {{ busy ? '正在写入，请勿关闭…' : `写入 ${count} 项改动到 ${serverLabel}` }}
      </button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.changes {
  margin: 0;
  padding: 0;
  list-style: none;
}

.change {
  display: grid;
  gap: 2px;
  padding: 10px var(--cell-x);
}

.change + .change {
  border-top: 1px solid var(--line);
}

.change__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}

.change__name,
.change__values {
  min-width: 0;
  overflow-wrap: anywhere;
}

.change__action {
  flex: none;
  color: var(--muted);
  font-size: 0.8125rem;
}

.change__action--add {
  color: var(--ok);
}

.change__action--remove {
  color: var(--warn);
}

.change__values {
  color: var(--muted);
  font-size: 0.875rem;
}

.change__arrow {
  margin: 0 6px;
}

.change__after {
  color: var(--text);
}
</style>
