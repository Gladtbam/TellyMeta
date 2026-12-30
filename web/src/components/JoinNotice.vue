<script setup lang="ts">
import { CircleCheck, ExternalLink } from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, ref, useId } from 'vue'
import type { JoinNoticeContent } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import { rememberOpenedLink, splitLinks, wasLinkOpened } from '@/lib/joinNotice'
import { openLink } from '@/lib/telegram'

/** 入群须知正文与确认按钮；每次重新阅读时应重新创建。 */
const props = defineProps<{ notice: JoinNoticeContent; busy?: boolean }>()
const emit = defineEmits<{ confirm: [answer: string, isLinkOpened: boolean] }>()

const name = useId()
const answer = ref('')
const isLinkOpened = ref(wasLinkOpened(props.notice.url))
const hasReachedEnd = ref(false)
const secondsLeft = ref(props.notice.wait_seconds)
const parts = computed(() => splitLinks(props.notice.text))

function openNoticeLink() {
  isLinkOpened.value = true
  rememberOpenedLink(props.notice.url)
  openLink(props.notice.url)
}

const end = ref<HTMLElement | null>(null)
let observer: IntersectionObserver | null = null
let timer = 0
onMounted(() => {
  const deadline = performance.now() + props.notice.wait_seconds * 1000
  timer = window.setInterval(() => {
    secondsLeft.value = Math.max(0, Math.ceil((deadline - performance.now()) / 1000))
    if (!secondsLeft.value) window.clearInterval(timer)
  }, 250)
  // 下方留出悬浮按钮的高度，被按钮挡住时不算看到
  observer = new IntersectionObserver(
    ([entry]) => {
      if (entry?.isIntersecting) hasReachedEnd.value = true
    },
    { rootMargin: '0px 0px -72px 0px' },
  )
  if (end.value) observer.observe(end.value)
})
onBeforeUnmount(() => {
  window.clearInterval(timer)
  observer?.disconnect()
})

/** 还不能继续的原因；空字符串表示可以继续。 */
const blocker = computed(() => {
  if (!hasReachedEnd.value) return '请阅读到底部'
  if (props.notice.url && !isLinkOpened.value) return '请先打开链接阅读'
  if (secondsLeft.value > 0) return `请继续阅读（${secondsLeft.value} 秒）`
  if (props.notice.question && !answer.value) return '请先回答问题'
  return ''
})
</script>

<template>
  <form class="notice-form stack" @submit.prevent="!blocker && !busy && emit('confirm', answer, isLinkOpened)">
    <AppSection title="入群须知">
      <p v-if="notice.text" class="notice-text">
        <template v-for="(part, index) in parts" :key="index">
          <a v-if="part.url" :href="part.url" @click.prevent="openLink(part.url)">{{ part.text }}</a>
          <template v-else>{{ part.text }}</template>
        </template>
      </p>
      <AppCell
        v-if="notice.url"
        action
        tone="accent"
        :title="isLinkOpened ? '已打开，可再次查看' : '打开链接阅读'"
        :subtitle="notice.url"
        @click="openNoticeLink"
      >
        <template #icon>
          <component :is="isLinkOpened ? CircleCheck : ExternalLink" class="cell__icon" :size="22" aria-hidden="true" />
        </template>
      </AppCell>
    </AppSection>

    <AppSection v-if="notice.question" title="请根据须知回答">
      <fieldset class="question">
        <legend class="question__title">{{ notice.question }}</legend>
        <label v-for="option in notice.options" :key="option" class="cell">
          <input v-model="answer" class="question__radio" type="radio" :name="name" :value="option" />
          <span class="cell__body">{{ option }}</span>
        </label>
      </fieldset>
    </AppSection>
    <div ref="end" class="notice-end" aria-hidden="true" />

    <div class="notice-bar">
      <button
        type="submit"
        class="button button--block"
        :class="{ 'is-waiting': blocker }"
        :disabled="Boolean(blocker) || busy"
      >
        {{ busy ? '正在提交…' : blocker || '我已阅读，继续' }}
      </button>
    </div>
  </form>
</template>

<style scoped>
.notice-text {
  padding: 14px var(--cell-x);
  line-height: 1.7;
  white-space: pre-wrap;
}

.notice-text a {
  color: var(--link);
  text-decoration: underline;
}

.question {
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
}

.question__title {
  /* 让 legend 按普通块排版，与下方选项对齐 */
  float: left;
  width: 100%;
  padding: 14px var(--cell-x) 6px;
  font-weight: 600;
}

.question .cell {
  clear: both;
}

.question .cell + .cell {
  border-top: 1px solid var(--line);
}

.question__radio {
  flex: none;
  width: 20px;
  height: 20px;
  margin: 0;
  accent-color: var(--accent);
}

.notice-form > .notice-end {
  height: 1px;
  margin-top: 0;
}

.notice-bar {
  position: sticky;
  z-index: 10;
  bottom: calc(var(--inset-bottom) + 10px);
  border-radius: var(--radius-small);
  background: var(--bg);
}

.notice-bar .button {
  font-variant-numeric: tabular-nums;
}

/* 按钮上的文字说明还差哪一步，需要保持清晰 */
.notice-bar .is-waiting {
  background: var(--fill-strong);
  color: var(--text);
  opacity: 1;
}
</style>
