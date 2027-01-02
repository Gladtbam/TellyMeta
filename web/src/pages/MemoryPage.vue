<script setup lang="ts">
import { computed, onScopeDispose, reactive, ref, watch } from 'vue'
import { call } from '@/api/client'
import type { MemoryRound } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import GameStatus from '@/components/GameStatus.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { showError } from '@/lib/feedback'
import { formatClock } from '@/lib/format'
import { useGameRound } from '@/lib/gameRound'
import { haptic } from '@/lib/telegram'

const props = defineProps<{ roundId: number }>()

/** 没有配对的两张牌展示多久后盖回去。 */
const SHOW_TIME = 900

const path = { round_id: props.roundId }
const { round, error, loading, load, now, remaining, active, banner } = useGameRound<MemoryRound>(() =>
  call('get', '/api/miniapp/games/memory/{round_id}', { path }),
)
void load()

const faces = reactive(new Map<number, string>())
const matched = reactive(new Set<number>())
const opened = ref<number | null>(null)
const steps = ref(0)
const startedAt = ref(0)
/** 正等待服务器返回的牌，以及配错后正在展示的两张。 */
const pending = ref<number | null>(null)
const mismatch = ref<number[]>([])
let coverTimer = 0
onScopeDispose(() => window.clearTimeout(coverTimer))

// 重新打开页面或重新加载后，恢复到已经翻开的状态
watch(round, (next) => {
  if (!next) return
  window.clearTimeout(coverTimer)
  mismatch.value = []
  faces.clear()
  matched.clear()
  opened.value = next.opened ?? null
  for (const [key, image] of Object.entries(next.faces)) {
    const index = Number(key)
    faces.set(index, image)
    if (index !== next.opened) matched.add(index)
  }
  steps.value = next.steps
  startedAt.value = Date.now() - next.elapsed_seconds * 1000
})

const playing = computed(() => active.value && !!round.value?.is_started && !round.value.is_finished)
const elapsed = computed(() => {
  if (!round.value?.is_started) return 0
  return playing.value ? Math.max(0, (now.value - startedAt.value) / 1000) : round.value.elapsed_seconds
})

const { busy, run } = useAction()
const start = () =>
  run('start', async () => {
    await call('post', '/api/miniapp/games/memory/{round_id}/start', { path })
    await load()
  })

function cover() {
  window.clearTimeout(coverTimer)
  for (const index of mismatch.value) faces.delete(index)
  mismatch.value = []
}

async function flip(index: number) {
  if (!playing.value || pending.value !== null || index === opened.value || matched.has(index)) return
  // 不必等上一对盖回去，直接翻下一张
  if (mismatch.value.length) cover()
  pending.value = index
  haptic.select()
  try {
    const result = await call('post', '/api/miniapp/games/memory/{round_id}/flip', { path, body: { index } })
    faces.set(index, result.image)
    steps.value = result.steps
    const first = opened.value
    if (first === null) {
      opened.value = index
    } else {
      opened.value = null
      if (result.is_match) {
        matched.add(first).add(index)
        haptic.success()
      } else {
        mismatch.value = [first, index]
        coverTimer = window.setTimeout(cover, SHOW_TIME)
      }
    }
    if (result.is_finished) await load()
  } catch (e) {
    showError(e)
    // 请求可能已经生效，以服务器上的牌面为准
    await load()
  } finally {
    pending.value = null
  }
}

const label = (index: number) => {
  const place = `第 ${index + 1} 张`
  if (matched.has(index)) return `${place}，已配对`
  return faces.has(index) ? `${place}，已翻开` : `${place}，未翻开`
}
const finished = computed(() => {
  const current = round.value
  if (!current?.is_finished || current.status !== 'active') return ''
  return `翻完了，暂列第 ${current.my_place} 名。截止时公布最终名次。`
})
</script>

<template>
  <main class="page">
    <template v-if="!round">
      <h1 class="page__title">海报翻牌</h1>
      <StateView :loading="loading" :error="error" @retry="load" />
    </template>
    <template v-else>
      <GameStatus
        title="海报翻牌"
        :remaining="remaining"
        :active="active"
        :banner="finished ? { ok: true, text: finished } : banner"
        :stats="[
          ['用时', formatClock(elapsed)],
          ['步数', steps],
          ['已配对', `${matched.size / 2}/${round.cards / 2}`],
        ]"
      />

      <template v-if="active && !round.is_started">
        <p class="lead">
          每次翻开两张，海报相同就消除。步数最少的前 {{ round.max_winners }} 名获奖，步数相同时用时短的在前。
        </p>
        <button type="button" class="button button--block" :disabled="busy !== null" @click="start">
          {{ busy ? '正在发牌…' : '开始翻牌' }}
        </button>
      </template>
      <div v-else-if="round.is_started" class="board" :class="{ 'is-over': round.is_finished }" role="group" aria-label="牌面">
        <button
          v-for="index in Array.from({ length: round.cards }, (_, i) => i)"
          :key="index"
          type="button"
          class="tile"
          :class="{ 'is-open': faces.has(index), 'is-matched': matched.has(index), 'is-pending': pending === index }"
          :aria-label="label(index)"
          :disabled="!playing"
          @click="flip(index)"
        >
          <img v-if="faces.has(index)" :src="faces.get(index)" alt="" />
        </button>
      </div>

      <AppSection :title="round.status === 'active' ? '排名 · 进行中' : '排名 · 已结束'">
        <StateView v-if="!round.results.length" empty="还没有人翻完" />
        <AppCell
          v-for="(result, index) in round.results"
          :key="result.user_id"
          :title="`${index + 1}. ${result.name}`"
          :subtitle="`${result.steps} 步，用时 ${result.seconds} 秒`"
          :value="round.winners?.find((winner) => winner.user_id === result.user_id)?.reward_summary"
        />
      </AppSection>
    </template>
  </main>
</template>

<style scoped>
.lead {
  margin-bottom: 14px;
  padding: 0 var(--cell-x);
  font-size: 0.9375rem;
}

.board {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  max-width: 440px;
  margin: 0 auto;
}

.tile {
  position: relative;
  overflow: hidden;
  aspect-ratio: 3 / 4;
  min-width: 0;
  border-radius: 10px;
  background: repeating-linear-gradient(45deg, var(--accent) 0 8px, color-mix(in srgb, var(--accent) 82%, #000) 8px 16px);
  transition: opacity 0.25s;
}

.tile.is-open {
  background: var(--fill-strong);
}

.tile.is-pending {
  opacity: 0.6;
}

.tile.is-matched {
  opacity: 0.45;
}

/* 翻完后完整显示自己的牌面 */
.is-over .tile.is-matched {
  opacity: 1;
}

.tile img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.tile:active:not(:disabled) {
  opacity: 0.75;
}

.board ~ .section,
.lead ~ .section {
  margin-top: var(--gap-section);
}

@media (prefers-reduced-motion: reduce) {
  .tile {
    transition: none;
  }
}
</style>
