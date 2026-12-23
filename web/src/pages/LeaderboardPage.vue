<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { call } from '@/api/client'
import type { LeaderboardBoard, LeaderboardPeriod } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import RadioChips from '@/components/RadioChips.vue'
import SegmentedTabs from '@/components/SegmentedTabs.vue'
import StateView from '@/components/StateView.vue'
import { BOARDS, PERIODS } from '@/lib/leaderboards'
import { createResource } from '@/lib/resource'
import { me } from '@/stores/me'

const props = defineProps<{ board: LeaderboardBoard | null }>()
const router = useRouter()
if (!me.data.value) void me.load()

const boards = computed(() => me.data.value?.leaderboards ?? [])
const board = computed<LeaderboardBoard | undefined>({
  get: () => (props.board && boards.value.includes(props.board) ? props.board : boards.value[0]),
  set: (value) => void router.replace(`/leaderboards/${value}`),
})
const info = computed(() => (board.value ? BOARDS[board.value] : null))

const chosen = ref<LeaderboardPeriod>('week')
/** 切换榜单时尽量沿用已选的统计范围。 */
const period = computed<LeaderboardPeriod>({
  get: () => {
    const periods = info.value?.periods ?? []
    return periods.includes(chosen.value) ? chosen.value : (periods[0] ?? 'total')
  },
  set: (value) => (chosen.value = value),
})

const { data, error, loading, load } = createResource(() =>
  call('get', '/api/miniapp/leaderboards/{board}', {
    path: { board: board.value as LeaderboardBoard },
    query: { period: period.value },
  }),
)
watch(
  [board, period],
  () => {
    data.value = null
    if (board.value) void load()
  },
  { immediate: true },
)

const footer = computed(() => {
  if (period.value === 'streak') return '昨天和今天都没有签到时，连续天数会清零。'
  const start = data.value?.start_date
  return `${start ? `从 ${start} 开始统计。` : ''}${info.value?.note ?? ''}`
})
const emptyText = computed(() =>
  me.data.value?.is_group_member === false ? '加入群组后才能查看榜单' : '暂时没有开放的榜单',
)
</script>

<template>
  <main class="page">
    <h1 class="page__title">榜单</h1>
    <StateView
      v-if="!board || !info"
      :loading="me.loading.value"
      :error="me.error.value"
      :empty="emptyText"
      @retry="me.load"
    />
    <template v-else>
      <SegmentedTabs
        v-if="boards.length > 1"
        v-model="board"
        label="榜单"
        :tabs="boards.map((id) => ({ id, label: BOARDS[id].label }))"
      />
      <RadioChips
        v-if="info.periods.length > 1"
        v-model="period"
        label="统计范围"
        :options="info.periods.map((value) => ({ value, label: PERIODS[value] }))"
      />

      <StateView v-if="!data" :loading="loading" :error="error" @retry="load" />
      <template v-else>
        <AppSection>
          <div class="mine">
            <span class="mine__rank">{{ data.my_rank ? `第 ${data.my_rank} 名` : '你还没有上榜' }}</span>
            <span v-if="data.my_rank" class="mine__value">{{ info.format(data.my_value ?? 0) }}</span>
            <span class="mine__count">共 {{ data.participant_count }} 人上榜</span>
          </div>
        </AppSection>
        <AppSection v-if="data.entries.length" :title="`前 ${data.entries.length} 名`" :footer="footer">
          <ol class="ranks">
            <li v-for="(entry, index) in data.entries" :key="index" class="cell" :class="{ 'is-me': entry.is_me }">
              <span class="ranks__no" :class="entry.rank <= 3 && `ranks__no--${entry.rank}`">
                <span class="sr-only">第</span>{{ entry.rank }}<span class="sr-only">名</span>
              </span>
              <span class="ranks__name">{{ entry.name }}</span>
              <span v-if="entry.is_me" class="ranks__me">我</span>
              <span class="ranks__value">{{ info.format(entry.value) }}</span>
            </li>
          </ol>
        </AppSection>
        <AppSection v-else :footer="footer">
          <StateView empty="这段时间还没有人上榜" />
        </AppSection>
      </template>
    </template>
  </main>
</template>

<style scoped>
.radios ~ .section {
  margin-top: 16px;
}

.mine {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 12px;
  padding: 14px var(--cell-x);
  font-variant-numeric: tabular-nums;
}

.mine__rank {
  font-size: 1.375rem;
  font-weight: 650;
  line-height: 1.2;
}

.mine__value {
  color: var(--muted);
}

.mine__count {
  margin-left: auto;
  color: var(--muted);
  font-size: 0.875rem;
}

.ranks {
  margin: 0;
  padding: 0;
  list-style: none;
}

.ranks > li + li {
  border-top: 1px solid var(--line);
}

.ranks__no {
  display: grid;
  flex: none;
  place-items: center;
  min-width: 28px;
  height: 28px;
  border-radius: 999px;
  color: var(--muted);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.ranks__no--1,
.ranks__no--2,
.ranks__no--3 {
  color: #1c1c1e;
}

.ranks__no--1 {
  background: #f2b824;
}

.ranks__no--2 {
  background: #bcc3cd;
}

.ranks__no--3 {
  background: #d9986a;
}

.ranks__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.is-me .ranks__name {
  font-weight: 600;
}

.ranks__me {
  flex: none;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--accent);
  color: var(--on-accent);
  font-size: 0.75rem;
}

.ranks__value {
  flex: none;
  margin-left: auto;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
</style>
