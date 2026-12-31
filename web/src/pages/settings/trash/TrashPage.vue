<script setup lang="ts">
import { Info, TriangleAlert } from '@lucide/vue'
import { onScopeDispose, ref } from 'vue'
import { call } from '@/api/client'
import type { TrashSync } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import { showError, showToast } from '@/lib/feedback'
import { formatDate } from '@/lib/format'
import { createResource } from '@/lib/resource'
import TrashEditor from './TrashEditor.vue'

const POLL_INTERVAL = 2000

const props = defineProps<{ serverId: number }>()
const sync = createResource(() =>
  call('get', '/api/settings/servers/{server_id}/trash', { path: { server_id: props.serverId } }),
)
/** 每次读取后重建编辑器，使其以最新的指南和已保存的选择为准。 */
const version = ref(0)
const editor = ref<InstanceType<typeof TrashEditor> | null>(null)
/** 推荐配置已更新，但编辑器里还有未保存的修改。 */
const isOutdated = ref(false)
const reload = async () => {
  await sync.load()
  version.value += 1
  isOutdated.value = false
}

const refreshing = ref(false)
const guideError = ref('')
let timer = 0
onScopeDispose(() => clearTimeout(timer))

function watchGuide(status: TrashSync['guide'], previous: string | null | undefined) {
  refreshing.value = status.refreshing
  guideError.value = status.error
  if (status.refreshing) {
    timer = window.setTimeout(async () => {
      try {
        watchGuide(await call('get', '/api/settings/trash_guides'), previous)
      } catch (e) {
        refreshing.value = false
        showError(e)
      }
    }, POLL_INTERVAL)
  } else if (!status.error) {
    if (status.revision === previous) showToast('已是最新版本')
    else if (editor.value?.isDirty) isOutdated.value = true
    else void reload()
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  guideError.value = ''
  const previous = sync.data.value?.guide.revision
  try {
    watchGuide(await call('post', '/api/settings/trash_guides/refresh'), previous)
  } catch (e) {
    refreshing.value = false
    showError(e)
  }
}

void sync.load().then(() => {
  const guide = sync.data.value?.guide
  if (!guide) return
  guideError.value = guide.error
  if (guide.refreshing) watchGuide(guide, guide.revision)
})
</script>

<template>
  <StateView v-if="!sync.data.value" :loading="sync.loading.value" :error="sync.error.value" @retry="sync.load" />
  <template v-else>
    <p class="page__lead">
      {{ sync.data.value.server_name }} · 把推荐配置和您自己的修改一起写入，只同步选择的部分。
    </p>
    <TrashEditor
      v-if="sync.data.value.options"
      :key="version"
      ref="editor"
      :server-id="serverId"
      :sync="sync.data.value"
      :options="sync.data.value.options"
      @reload="reload"
    />
    <AppSection title="推荐配置">
      <AppCell
        action
        :title="sync.data.value.guide.revision ? '检查更新' : '下载推荐配置'"
        :subtitle="
          refreshing
            ? '正在从 GitHub 获取，可能需要几分钟，可以先离开本页'
            : sync.data.value.guide.revision
              ? `当前版本：${formatDate(sync.data.value.guide.published_at)}`
              : '首次使用需要下载约 25 MB'
        "
        :busy="refreshing"
        @click="refresh"
      />
      <p v-if="isOutdated" class="notice notice--info" role="status">
        <Info :size="20" aria-hidden="true" />
        <span>新的推荐配置已下载。保存或还原上面的修改后，重新打开本页查看。</span>
      </p>
      <p v-if="guideError" class="notice notice--warn" role="alert">
        <TriangleAlert :size="20" aria-hidden="true" />
        <span>{{ guideError }}</span>
      </p>
      <template #footer>
        内容来自 TRaSH Guides（trash-guides.info，MIT 许可）。选择了同步内容后，每天自动检查更新，有改动时通知管理员。
      </template>
    </AppSection>
  </template>
</template>
