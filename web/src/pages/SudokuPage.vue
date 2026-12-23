<script setup lang="ts">
import { Eraser, Pencil, Undo2 } from '@lucide/vue'
import { computed, onScopeDispose, type Ref, ref } from 'vue'
import { call, errorMessage } from '@/api/client'
import type { SudokuRound } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useAction } from '@/lib/action'
import { formatClock } from '@/lib/format'
import { createResource } from '@/lib/resource'
import { haptic } from '@/lib/telegram'

const props = defineProps<{ roundId: number | null }>()

const UNDO_LIMIT = 200
interface Move {
  index: number
  value: string
  notes: string[]
}

const values = ref<string[]>([])
const notes = ref<string[][]>([])
const history = ref<Move[]>([])
const selected = ref(-1)
const noteMode = ref(false)
const steps = ref(0)
const submitError = ref('')

const now = ref(Date.now())
const startedAt = ref(0)
const endsAt = ref(0)
const ticker = window.setInterval(() => (now.value = Date.now()), 500)
onScopeDispose(() => window.clearInterval(ticker))

const current = createResource<SudokuRound>(async () => {
  const id = round.value?.round_id ?? props.roundId
  const next = id
    ? await call('get', '/api/miniapp/games/sudoku/{round_id}', { path: { round_id: id } })
    : await call('get', '/api/miniapp/games/sudoku/current')
  now.value = Date.now()
  endsAt.value = now.value + next.remaining_seconds * 1000
  // 提交后刷新榜单时保留已填的盘面
  if (round.value?.round_id !== next.round_id) {
    startedAt.value = now.value
    values.value = next.puzzle.split('')
    notes.value = Array.from({ length: 81 }, () => [])
    history.value = []
    steps.value = 0
  }
  return next
})
const { error, loading, load } = current
const round: Ref<SudokuRound | null> = current.data
void load()

const winners = computed(() => round.value?.winners ?? [])
const remaining = computed(() => Math.max(0, Math.ceil((endsAt.value - now.value) / 1000)))
const active = computed(
  () => round.value?.status === 'active' && !round.value.already_won && remaining.value > 0,
)
const elapsed = ref(0)
const elapsedText = computed(() => {
  if (active.value) elapsed.value = (now.value - startedAt.value) / 1000
  return formatClock(elapsed.value)
})
const complete = computed(() => values.value.length === 81 && !values.value.includes('0'))

const isGiven = (index: number) => round.value?.puzzle[index] !== '0'
const canEdit = computed(() => active.value && selected.value >= 0 && !isGiven(selected.value))

const rowOf = (index: number) => Math.floor(index / 9)
const boxOf = (index: number) => Math.floor(index / 27) * 3 + Math.floor((index % 9) / 3)

function cellClass(index: number) {
  const current = selected.value
  const value = values.value[index]
  return {
    'is-given': isGiven(index),
    'is-selected': index === current,
    'is-same': index !== current && current >= 0 && value !== '0' && value === values.value[current],
    'is-related':
      current >= 0 &&
      index !== current &&
      (rowOf(index) === rowOf(current) || index % 9 === current % 9 || boxOf(index) === boxOf(current)),
  }
}

function cellLabel(index: number): string {
  const value = values.value[index]
  const place = `第 ${rowOf(index) + 1} 行第 ${(index % 9) + 1} 列`
  if (value !== '0') return `${place}，${value}${isGiven(index) ? '，题目给定' : ''}`
  const marks = notes.value[index]
  return `${place}，${marks?.length ? `笔记 ${marks.join('、')}` : '空'}`
}

function record(index: number) {
  history.value.push({ index, value: values.value[index]!, notes: [...notes.value[index]!] })
  if (history.value.length > UNDO_LIMIT) history.value.shift()
  steps.value += 1
  submitError.value = ''
}

function enterDigit(digit: string) {
  if (!canEdit.value) return
  const index = selected.value
  record(index)
  haptic.select()
  if (noteMode.value) {
    const marks = notes.value[index]!
    values.value[index] = '0'
    notes.value[index] = marks.includes(digit)
      ? marks.filter((mark) => mark !== digit)
      : [...marks, digit].sort()
  } else {
    values.value[index] = digit
    notes.value[index] = []
  }
}

function erase() {
  if (!canEdit.value) return
  record(selected.value)
  values.value[selected.value] = '0'
  notes.value[selected.value] = []
}

function undo() {
  const move = active.value ? history.value.pop() : undefined
  if (!move) return
  values.value[move.index] = move.value
  notes.value[move.index] = move.notes
  selected.value = move.index
}

const ARROWS: Record<string, number> = { ArrowUp: -9, ArrowDown: 9, ArrowLeft: -1, ArrowRight: 1 }
const board = ref<HTMLElement | null>(null)
function onKeydown(event: KeyboardEvent) {
  if (/^[1-9]$/.test(event.key)) enterDigit(event.key)
  else if (event.key === 'Backspace' || event.key === 'Delete') erase()
  else if (event.key in ARROWS) {
    const next = Math.max(0, selected.value) + ARROWS[event.key]!
    if (next < 0 || next > 80) return
    selected.value = next
    board.value?.querySelectorAll<HTMLElement>('button')[next]?.focus()
  } else return
  event.preventDefault()
}

const { busy, run } = useAction()
const submit = () =>
  run('submit', async () => {
    if (!round.value) return
    try {
      await call('post', '/api/miniapp/games/sudoku/{round_id}/submit', {
        path: { round_id: round.value.round_id },
        body: { grid: values.value.join('') },
      })
      haptic.success()
      await load()
    } catch (e) {
      haptic.error()
      submitError.value = errorMessage(e)
    }
  })

const banner = computed(() => {
  const current = round.value
  if (!current) return null
  if (current.already_won) {
    return current.my_pending_claim
      ? {
          ok: false,
          text: `你已获奖（${current.my_reward_summary}），但激活码私聊未送达。请先向机器人发送 /start，再到主群的游戏卡片点击补领。`,
        }
      : { ok: true, text: `完赛成功，奖励：${current.my_reward_summary}` }
  }
  if (current.status !== 'active') return { ok: false, text: '本局挑战已结束。' }
  if (remaining.value <= 0) return { ok: false, text: '时间到，本局已截止。' }
  return submitError.value ? { ok: false, text: submitError.value } : null
})
</script>

<template>
  <main class="page">
    <template v-if="!round">
      <h1 class="page__title">数独挑战</h1>
      <StateView :loading="loading" :error="error" @retry="load" />
    </template>
    <template v-else>
      <header class="head">
        <h1 class="page__title">数独挑战</h1>
        <StatusBadge tone="info">{{ round.difficulty_label }}</StatusBadge>
      </header>

      <dl class="meta">
        <div><dt>剩余</dt><dd :class="{ 'is-urgent': active && remaining <= 60 }">{{ formatClock(remaining) }}</dd></div>
        <div><dt>用时</dt><dd>{{ elapsedText }}</dd></div>
        <div><dt>步数</dt><dd>{{ steps }}</dd></div>
        <div><dt>已获奖</dt><dd>{{ winners.length }}/{{ round.max_winners }}</dd></div>
      </dl>

      <p v-if="banner" class="banner" :class="{ 'is-ok': banner.ok }" role="status">{{ banner.text }}</p>

      <div ref="board" class="board" role="group" aria-label="数独盘面" @keydown="onKeydown">
        <button
          v-for="(value, index) in values"
          :key="index"
          type="button"
          class="board__cell"
          :class="cellClass(index)"
          :aria-label="cellLabel(index)"
          :aria-pressed="index === selected"
          @click="selected = index"
        >
          <template v-if="value !== '0'">{{ value }}</template>
          <span v-else-if="notes[index]?.length" class="board__notes">
            <span v-for="digit in 9" :key="digit">{{ notes[index]?.includes(String(digit)) ? digit : '' }}</span>
          </span>
        </button>
      </div>

      <template v-if="active">
        <div class="pad">
          <button
            v-for="digit in 9"
            :key="digit"
            type="button"
            class="pad__digit"
            :disabled="!canEdit"
            @click="enterDigit(String(digit))"
          >
            {{ digit }}
          </button>
        </div>
        <div class="tools">
          <button type="button" class="tools__item" :aria-pressed="noteMode" @click="noteMode = !noteMode">
            <Pencil :size="18" aria-hidden="true" />笔记{{ noteMode ? '开' : '关' }}
          </button>
          <button type="button" class="tools__item" :disabled="!canEdit" @click="erase">
            <Eraser :size="18" aria-hidden="true" />清除
          </button>
          <button type="button" class="tools__item" :disabled="!history.length" @click="undo">
            <Undo2 :size="18" aria-hidden="true" />撤销
          </button>
        </div>
        <button type="button" class="button button--block submit" :disabled="!complete || busy !== null" @click="submit">
          {{ busy ? '正在校验…' : '提交答案' }}
        </button>
      </template>

      <AppSection :title="round.status === 'active' ? '完赛榜 · 进行中' : '完赛榜 · 已结束'">
        <StateView v-if="!winners.length" empty="还没有人完赛" />
        <AppCell
          v-for="winner in winners"
          :key="winner.rank"
          :title="`${winner.rank}. ${winner.user_name}`"
          :subtitle="winner.elapsed_seconds != null ? `用时 ${winner.elapsed_seconds} 秒` : undefined"
          :value="winner.reward_summary"
        />
      </AppSection>
    </template>
  </main>
</template>

<style scoped>
.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-right: var(--cell-x);
}

.meta {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  margin: 14px 0 12px;
  padding: 0 var(--cell-x);
}

.meta dt {
  color: var(--muted);
  font-size: 0.8125rem;
}

.meta dd {
  margin: 0;
  font-size: 1.0625rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.meta .is-urgent {
  color: var(--danger);
}

.banner {
  margin-bottom: 12px;
  padding: 12px var(--cell-x);
  border-left: 4px solid var(--warn);
  border-radius: 8px;
  background: var(--surface);
  font-size: 0.9375rem;
}

.banner.is-ok {
  border-color: var(--ok);
}

.board {
  display: grid;
  grid-template-columns: repeat(9, 1fr);
  max-width: 460px;
  margin: 0 auto;
  overflow: hidden;
  border: 2px solid var(--text);
  border-radius: 8px;
  background: var(--surface);
}

.board__cell {
  display: grid;
  place-items: center;
  aspect-ratio: 1;
  min-width: 0;
  border-right: 1px solid var(--fill-strong);
  border-bottom: 1px solid var(--fill-strong);
  color: var(--link);
  font-size: clamp(1.125rem, 5.4vw, 1.625rem);
  font-variant-numeric: tabular-nums;
  text-align: center;
}

.board__cell:nth-child(9n) {
  border-right: 0;
}

.board__cell:nth-child(n + 73) {
  border-bottom: 0;
}

.board__cell:nth-child(9n + 3),
.board__cell:nth-child(9n + 6) {
  border-right: 2px solid var(--text);
}

.board__cell:nth-child(n + 19):nth-child(-n + 27),
.board__cell:nth-child(n + 46):nth-child(-n + 54) {
  border-bottom: 2px solid var(--text);
}

.board__cell.is-given {
  color: var(--text);
  font-weight: 600;
}

.board__cell.is-related {
  background: var(--fill);
}

.board__cell.is-same {
  background: var(--fill-strong);
}

.board__cell.is-selected {
  background: var(--accent);
  color: var(--on-accent);
}

.board__cell:focus-visible {
  outline-offset: -3px;
}

.board__notes {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  width: 100%;
  height: 100%;
  padding: 1px;
  font-size: clamp(0.5rem, 2.3vw, 0.6875rem);
  line-height: 1;
  place-items: center;
}

.pad {
  display: grid;
  grid-template-columns: repeat(9, 1fr);
  gap: 5px;
  max-width: 460px;
  margin: 14px auto 0;
}

.pad__digit {
  min-height: 50px;
  border-radius: 8px;
  background: var(--surface);
  font-size: 1.375rem;
  font-weight: 500;
  text-align: center;
}

.pad__digit:active:not(:disabled),
.tools__item:active:not(:disabled) {
  background: var(--fill-strong);
}

.pad__digit:disabled,
.tools__item:disabled {
  opacity: 0.45;
}

.tools {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px;
  max-width: 460px;
  margin: 10px auto 0;
}

.tools__item {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 44px;
  border-radius: 8px;
  background: var(--surface);
  font-size: 0.9375rem;
}

.tools__item[aria-pressed='true'] {
  background: var(--accent);
  color: var(--on-accent);
}

.submit {
  max-width: 460px;
  margin: 14px auto 0;
}

.submit ~ .section,
.board ~ .section {
  margin-top: var(--gap-section);
}
</style>
