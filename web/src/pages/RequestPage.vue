<script setup lang="ts">
import { ImageOff, Search } from '@lucide/vue'
import { computed, onScopeDispose, ref, watch } from 'vue'
import { call } from '@/api/client'
import type { MediaItem } from '@/api/types'
import BottomSheet from '@/components/BottomSheet.vue'
import MyRequestList from '@/components/MyRequestList.vue'
import SegmentedTabs from '@/components/SegmentedTabs.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useAction } from '@/lib/action'
import { showResult } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { activeDiscount, findAccount, me } from '@/stores/me'

const props = defineProps<{ serverId: number }>()
const path = { server_id: props.serverId }

// 费用只是辅助信息，加载失败不影响搜索
if (!me.data.value) void me.load()
const account = computed(() => findAccount(props.serverId))
const cost = computed(() => account.value?.request_points_cost ?? 0)
const costHint = computed(() => {
  if (cost.value <= 0) return '每次求片免费，提交后由管理员审核。'
  const base = account.value?.base_request_points_cost ?? cost.value
  const discount =
    activeDiscount.value && base > cost.value ? `（原价 ${base}，限时${activeDiscount.value.label}）` : ''
  return `每次求片预留 ${cost.value} 积分${discount}，被拒绝、撤销或超时会自动退还。`
})

const tab = ref<'search' | 'mine'>('search')
const libraries = createResource(() =>
  call('get', '/api/miniapp/tools/{server_id}/request/libraries', { path }),
)
const library = ref('')
void libraries.load().then(() => {
  library.value = libraries.data.value?.[0]?.name ?? ''
})

const query = ref('')
const results = createResource(async () => {
  const text = query.value.trim()
  if (!text || !library.value) return null
  return call('get', '/api/miniapp/tools/{server_id}/request/search', {
    path,
    query: { library: library.value, query: text },
  })
})

let timer = 0
function search(delay = 0) {
  window.clearTimeout(timer)
  timer = window.setTimeout(() => {
    results.data.value = null
    void results.load()
  }, delay)
}
// 搜索会请求外部服务，输入停顿后再发起
watch(query, () => search(800))
watch(library, () => search())
onScopeDispose(() => window.clearTimeout(timer))

const STATUS = {
  existing: { label: '已入库', tone: 'ok' },
  processing: { label: '已提交', tone: 'info' },
} as const
const statusOf = (item: MediaItem) => STATUS[item.status as keyof typeof STATUS]

const brokenPosters = ref(new Set<string>())
const posterOf = (item: MediaItem) =>
  item.poster && !brokenPosters.value.has(item.poster) ? item.poster : null

const selected = ref<MediaItem | null>(null)
const detailOpen = ref(false)
function openDetail(item: MediaItem) {
  selected.value = item
  detailOpen.value = true
}

const { busy, run } = useAction()
const submit = () =>
  run('submit', async () => {
    const item = selected.value
    if (!item) return
    const result = await call('post', '/api/miniapp/tools/{server_id}/request/submit', {
      path,
      body: { library_name: library.value, media_id: item.media_id },
    })
    item.status = 'processing'
    detailOpen.value = false
    void me.load()
    showResult(result.message, '求片已提交')
  })
</script>

<template>
  <main class="page">
    <h1 class="page__title">求片</h1>
    <p class="page__lead">{{ costHint }}</p>
    <SegmentedTabs
      v-model="tab"
      label="求片"
      :tabs="[
        { id: 'search', label: '搜索' },
        { id: 'mine', label: '我的求片' },
      ]"
    />

    <MyRequestList v-if="tab === 'mine'" />
    <template v-else>
      <StateView
        v-if="!libraries.data.value?.length"
        :loading="libraries.loading.value"
        :error="libraries.error.value"
        empty="该服务器暂未配置可求片的媒体库"
        @retry="libraries.load"
      />
      <template v-else>
        <form class="search" role="search" @submit.prevent="search()">
          <Search class="search__icon" :size="20" aria-hidden="true" />
          <input
            v-model="query"
            class="input search__input"
            type="search"
            placeholder="影片或剧集名称"
            aria-label="影片或剧集名称"
            enterkeyhint="search"
          />
        </form>
        <fieldset v-if="libraries.data.value.length > 1" class="libraries">
          <legend class="sr-only">媒体库</legend>
          <label v-for="item in libraries.data.value" :key="item.name" class="libraries__item">
            <input v-model="library" class="sr-only" type="radio" name="library" :value="item.name" />
            <span>{{ item.name }}</span>
          </label>
        </fieldset>

        <ul v-if="results.data.value?.length" class="posters">
          <li v-for="item in results.data.value" :key="item.media_id">
            <button type="button" class="poster" @click="openDetail(item)">
              <span class="poster__frame">
                <img
                  v-if="posterOf(item)"
                  :src="posterOf(item)!"
                  alt=""
                  loading="lazy"
                  @error="brokenPosters.add(item.poster!)"
                />
                <ImageOff v-else :size="28" :stroke-width="1.5" aria-hidden="true" />
                <StatusBadge v-if="statusOf(item)" class="poster__status" :tone="statusOf(item).tone">
                  {{ statusOf(item).label }}
                </StatusBadge>
              </span>
              <span class="poster__title">{{ item.title }}</span>
              <span class="poster__year">{{ item.year }}</span>
            </button>
          </li>
        </ul>
        <StateView
          v-else
          :loading="results.loading.value"
          :error="results.error.value"
          :empty="results.data.value ? '没有找到相关影片，换个名称试试' : '输入名称开始搜索'"
          @retry="search()"
        />
      </template>
    </template>

    <BottomSheet v-model="detailOpen" :title="selected?.title ?? ''">
      <div v-if="selected" class="detail">
        <img v-if="posterOf(selected)" class="detail__poster" :src="posterOf(selected)!" alt="" />
        <div class="detail__text">
          <p class="detail__meta">{{ [selected.year, library].filter(Boolean).join(' · ') }}</p>
          <StatusBadge v-if="statusOf(selected)" :tone="statusOf(selected).tone">
            {{ statusOf(selected).label }}
          </StatusBadge>
          <p>{{ selected.overview || '暂无简介' }}</p>
        </div>
      </div>
      <template v-if="selected?.status === 'new'" #footer>
        <button type="button" class="button" :disabled="busy !== null" @click="submit">
          {{ busy ? '正在提交…' : cost > 0 ? `提交求片（预留 ${cost} 积分）` : '提交求片' }}
        </button>
      </template>
    </BottomSheet>
  </main>
</template>

<style scoped>
.search {
  position: relative;
  margin-top: 16px;
}

.search__icon {
  position: absolute;
  top: 13px;
  left: 14px;
  color: var(--muted);
  pointer-events: none;
}

.search__input {
  min-height: 46px;
  padding-left: 44px;
  background: var(--surface);
}

.libraries {
  display: flex;
  gap: 8px;
  min-width: 0;
  margin: 12px 0 0;
  padding: 0;
  overflow-x: auto;
  border: 0;
  scrollbar-width: none;
}

.libraries__item {
  position: relative;
  flex: none;
  cursor: pointer;
}

.libraries__item span {
  display: block;
  padding: 8px 14px;
  border-radius: 999px;
  background: var(--surface);
  font-size: 0.875rem;
}

.libraries__item input:checked + span {
  background: var(--accent);
  color: var(--on-accent);
}

.libraries__item input:focus-visible + span {
  outline: 2px solid var(--link);
  outline-offset: -2px;
}

.posters {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(104px, 1fr));
  gap: 16px 10px;
  margin: 16px 0 0;
  padding: 0;
  list-style: none;
}

.poster {
  display: block;
  width: 100%;
}

.poster__frame {
  position: relative;
  display: grid;
  place-items: center;
  overflow: hidden;
  aspect-ratio: 2 / 3;
  border-radius: 10px;
  background: var(--fill);
  color: var(--muted);
}

.poster__frame img {
  position: absolute;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.poster__status {
  position: absolute;
  top: 6px;
  left: 6px;
  background: var(--surface);
}

.poster__title {
  display: -webkit-box;
  margin-top: 6px;
  overflow: hidden;
  font-size: 0.875rem;
  line-height: 1.3;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.poster__year {
  color: var(--muted);
  font-size: 0.8125rem;
}

.detail {
  display: flex;
  gap: 16px;
  padding: 0 var(--cell-x);
}

.detail__poster {
  flex: none;
  align-self: flex-start;
  width: 112px;
  border-radius: 10px;
}

.detail__text {
  display: grid;
  gap: 8px;
  align-content: start;
  justify-items: start;
  line-height: 1.55;
}

.detail__meta {
  color: var(--muted);
  font-size: 0.875rem;
}
</style>
