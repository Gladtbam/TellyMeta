<script setup lang="ts">
import { computed, ref } from 'vue'
import { call } from '@/api/client'
import type { OrderRound } from '@/api/types'
import GameStatus from '@/components/GameStatus.vue'
import GameWinners from '@/components/GameWinners.vue'
import StateView from '@/components/StateView.vue'
import { useGameRound } from '@/lib/gameRound'
import { haptic } from '@/lib/telegram'

const props = defineProps<{ roundId: number }>()

const path = { round_id: props.roundId }
const { round, error, loading, load, remaining, active, banner, submitError, busy, submit } =
  useGameRound<OrderRound>(() => call('get', '/api/miniapp/games/order/{round_id}', { path }))
void load()

/** 已经选好的影片，从最早到最晚。 */
const picked = ref<number[]>([])
const canPick = computed(() => active.value && (round.value?.attempts_left ?? 0) > 0)
const isRevealed = computed(() => !!round.value?.answer)
const complete = computed(() => picked.value.length === round.value?.films.length)

/** 公布答案后按正确顺序排列，并显示年份。 */
const films = computed(() => {
  const all = (round.value?.films ?? []).map((film, index) => ({ ...film, index }))
  const answer = round.value?.answer
  return answer ? answer.map((index) => all[index]!) : all
})
const placeOf = (index: number) =>
  (round.value?.answer ?? picked.value).indexOf(index) + 1

function toggle(index: number) {
  if (!canPick.value || busy.value) return
  haptic.select()
  submitError.value = ''
  const place = picked.value.indexOf(index)
  if (place < 0) picked.value.push(index)
  // 取消一部时，后面的也要重新选，序号不会自己改变
  else picked.value.splice(place)
}

async function confirm() {
  const attemptsLeft = round.value?.attempts_left
  await submit(() =>
    call('post', '/api/miniapp/games/order/{round_id}/submit', { path, body: { order: picked.value } }),
  )
  // 提交得太快时不占用次数，保留排好的顺序
  if (round.value?.attempts_left !== attemptsLeft) picked.value = []
}

const lead = computed(() => {
  if (isRevealed.value) return '正确顺序，从早到晚：'
  if (!canPick.value) return active.value ? '提交次数已用完，结束后公布答案。' : ''
  const next = picked.value.length + 1
  if (complete.value) return '排好了，确认后提交；点影片可以改。'
  return next === 1 ? '先点最早上映的一部。' : `再点第 ${next} 早的一部，点已选的可以取消。`
})
</script>

<template>
  <main class="page">
    <template v-if="!round">
      <h1 class="page__title">影视排序</h1>
      <StateView :loading="loading" :error="error" @retry="load" />
    </template>
    <template v-else>
      <GameStatus
        title="影视排序"
        :remaining="remaining"
        :active="active"
        :banner="banner"
        :stats="[
          ['还可提交', `${round.attempts_left} 次`],
          ['已获奖', `${round.winners?.length ?? 0}/${round.max_winners}`],
        ]"
      />
      <p v-if="lead" class="lead" aria-live="polite">{{ lead }}</p>

      <div class="films" :class="{ 'is-dense': films.length > 4 }" role="group" aria-label="按首次上映的年份从早到晚排列">
        <button
          v-for="film in films"
          :key="film.index"
          type="button"
          class="film"
          :class="{ 'is-picked': placeOf(film.index) > 0 }"
          :aria-pressed="placeOf(film.index) > 0"
          :disabled="!canPick"
          @click="toggle(film.index)"
        >
          <span class="film__poster" :class="{ 'is-empty': !film.poster }">
            <img v-if="film.poster" :src="film.poster" alt="" />
            <span v-if="placeOf(film.index)" class="film__place">{{ placeOf(film.index) }}</span>
          </span>
          <span class="film__title">{{ film.title }}</span>
          <span class="film__note">{{ film.kind }}{{ film.year ? ` · ${film.year}` : '' }}</span>
        </button>
      </div>

      <button
        v-if="canPick"
        type="button"
        class="button button--block submit"
        :disabled="!complete || busy !== null"
        @click="confirm"
      >
        {{ busy ? '正在核对…' : '提交顺序' }}
      </button>
      <GameWinners :round="round" empty="还没有人排对" />
    </template>
  </main>
</template>

<style scoped>
.lead {
  margin-bottom: 12px;
  padding: 0 var(--cell-x);
  font-size: 0.9375rem;
}

.films {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(136px, 1fr));
  gap: 12px;
}

.films.is-dense {
  grid-template-columns: repeat(auto-fill, minmax(96px, 1fr));
  gap: 8px;
}

.film {
  display: flex;
  flex-direction: column;
  min-width: 0;
  padding: 8px;
  border: 2px solid transparent;
  border-radius: var(--radius);
  background: var(--surface);
  text-align: center;
}

.film.is-picked {
  border-color: var(--accent);
}

.film__poster {
  position: relative;
  overflow: hidden;
  aspect-ratio: 2 / 3;
  border-radius: 8px;
  background: var(--fill-strong);
}

/* 更早的一局不再保留海报，只显示序号 */
.film__poster.is-empty {
  height: 46px;
  aspect-ratio: auto;
  background: none;
}

.film__poster img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.film__place {
  position: absolute;
  top: 6px;
  left: 6px;
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 1px 6px rgba(0, 0, 0, 0.45);
  color: var(--on-accent);
  font-size: 1.125rem;
  font-weight: 700;
}

.film__title {
  display: -webkit-box;
  overflow: hidden;
  margin-top: 8px;
  font-size: 0.9375rem;
  font-weight: 600;
  line-height: 1.3;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.film__note {
  margin-top: 2px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.submit {
  margin-top: 16px;
}

.films ~ .section {
  margin-top: var(--gap-section);
}
</style>
