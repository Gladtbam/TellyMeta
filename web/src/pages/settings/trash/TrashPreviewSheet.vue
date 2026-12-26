<script setup lang="ts">
import { ChevronRight, Info, TriangleAlert } from '@lucide/vue'
import { computed, ref, watch } from 'vue'
import { ApiError, call } from '@/api/client'
import type { TrashChange } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { showResult } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { countActions } from '@/lib/trash'

const props = defineProps<{ serverId: number; serverLabel: string }>()
const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ changed: [] }>()
const path = { server_id: props.serverId }

const preview = createResource(() => call('post', '/api/settings/servers/{server_id}/trash/preview', { path }))
const showAdded = ref(false)
watch(open, (isOpen) => {
  if (!isOpen) return
  showAdded.value = false
  preview.data.value = null
  void preview.load()
})
const totals = computed(() => countActions(preview.data.value))

const ACTION_LABELS: Record<TrashChange['action'], string> = { add: '新增', update: '更新', remove: '归零' }

/** 首次同步会新增几十个格式，合并为一行，避免挡住真正需要核对的改动。 */
const groups = computed(() =>
  (preview.data.value?.groups ?? []).map((group) => {
    const added = group.section === 'formats' ? group.changes.filter((item) => item.action === 'add') : []
    return { ...group, added, changes: group.changes.filter((item) => !added.includes(item)) }
  }),
)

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
      <p v-if="totals.total" class="totals">
        <template v-for="(label, action) in ACTION_LABELS" :key="action">
          <span v-if="totals[action]" class="totals__item" :class="`is-${action}`">
            {{ label }} <strong>{{ totals[action] }}</strong>
          </span>
        </template>
      </p>
      <AppSection
        v-if="preview.data.value.may_redownload || preview.data.value.issues.length || preview.data.value.notes.length"
      >
        <p v-if="preview.data.value.may_redownload" class="notice notice--info">
          <Info :size="20" aria-hidden="true" />
          <span>写入后，使用这个质量配置的影片可能会重新下载分数更高的版本。恢复配置不会撤回已开始的下载。</span>
        </p>
        <p v-for="issue in preview.data.value.issues" :key="issue" class="notice notice--warn">
          <TriangleAlert :size="20" aria-hidden="true" />
          <span>{{ issue }}</span>
        </p>
        <p v-for="note in preview.data.value.notes" :key="note" class="notice notice--info">
          <Info :size="20" aria-hidden="true" />
          <span>{{ note }}</span>
        </p>
      </AppSection>
      <StateView v-if="!totals.total" empty="没有需要写入的改动" />
      <AppSection v-for="group in groups" :key="group.title" :title="group.title">
        <ul v-if="group.changes.length" class="changes">
          <li v-for="change in group.changes" :key="change.name" :class="group.section === 'scores' ? 'score' : 'change'">
            <span class="change__name">
              {{ change.name }}
              <span v-if="change.custom" class="tag">自己改过</span>
            </span>
            <span v-if="change.before || change.after" class="change__values">
              <template v-if="change.before">
                {{ change.before }}<span class="change__arrow" role="img" aria-label="改为">→</span>
              </template>
              <span class="change__after">{{ change.after }}</span>
            </span>
          </li>
        </ul>
        <template v-if="group.added.length">
          <button type="button" class="cell" :aria-expanded="showAdded" @click="showAdded = !showAdded">
            <span class="cell__body">
              <span class="cell__title">新增 {{ group.added.length }} 个格式</span>
              <span class="cell__subtitle">{{ serverLabel }} 中还没有，写入分数前会先创建</span>
            </span>
            <ChevronRight class="cell__chevron added__arrow" :size="18" aria-hidden="true" />
          </button>
          <p v-if="showAdded" class="added">{{ group.added.map((item) => item.name).join('、') }}</p>
        </template>
      </AppSection>
    </template>
    <template v-if="totals.total" #footer>
      <button type="button" class="button" :disabled="busy !== null || preview.loading.value" @click="apply">
        {{ busy ? '正在写入，请勿关闭…' : `写入 ${totals.total} 项改动到 ${serverLabel}` }}
      </button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.totals {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 0 var(--cell-x);
}

.totals__item {
  padding: 4px 12px;
  border-radius: 999px;
  background: var(--fill);
  font-size: 0.875rem;
}

.totals__item::before {
  content: '';
  display: inline-block;
  width: 8px;
  height: 8px;
  margin-right: 6px;
  border-radius: 50%;
  background: var(--link);
}

.totals__item.is-add::before {
  background: var(--ok);
}

.totals__item.is-remove::before {
  background: var(--warn);
}

.changes {
  margin: 0;
  padding: 0;
  list-style: none;
}

.change,
.score {
  padding: 10px var(--cell-x);
}

.change {
  display: grid;
  gap: 2px;
}

/* 分数较短，与名称同行，便于从上到下扫一遍 */
.score {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}

.score .change__values {
  flex: none;
  font-size: 0.9375rem;
}

.change + .change,
.score + .score {
  border-top: 1px solid var(--line);
}

.change__name,
.change__values {
  min-width: 0;
  overflow-wrap: anywhere;
}

.change__values {
  color: var(--muted);
  font-size: 0.875rem;
  font-variant-numeric: tabular-nums;
}

.change__arrow {
  margin: 0 6px;
}

.change__after {
  color: var(--text);
  font-weight: 600;
}

.tag {
  margin-left: 4px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--fill);
  color: var(--muted);
  font-size: 0.75rem;
  white-space: nowrap;
}

.added__arrow {
  transition: transform 0.18s;
}

[aria-expanded='true'] > .added__arrow {
  transform: rotate(90deg);
}

.added {
  padding: 0 var(--cell-x) 12px;
  border-top: 0 !important;
  color: var(--muted);
  font-size: 0.875rem;
}
</style>
