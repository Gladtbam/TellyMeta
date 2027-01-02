<script setup lang="ts">
import { LoaderCircle } from '@lucide/vue'
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { describeTurnstileError, loadTurnstile, type Turnstile } from '@/lib/turnstile'

const props = defineProps<{
  siteKey: string
  /** 由管理员检查设置时使用，出错时不再提示联系管理员。 */
  setup?: boolean
}>()
const emit = defineEmits<{
  /** 完成验证后取得的令牌，只能使用一次；过期时为空。 */
  token: [value: string]
}>()

/** 组件规定的最小宽度；屏幕更窄时改用紧凑样式。 */
const MIN_WIDTH = 300

const container = ref<HTMLElement | null>(null)
const isLoading = ref(true)
const error = ref('')
let turnstile: Turnstile | null = null
let widgetId: string | undefined
let isGone = false

function remove() {
  if (widgetId !== undefined) turnstile?.remove(widgetId)
  widgetId = undefined
}

/** 令牌已经用掉但没有通过：说明原因，由用户决定何时重试，避免反复自动提交。 */
function fail(message: string) {
  remove()
  isLoading.value = false
  error.value = message
  emit('token', '')
}

async function start() {
  remove()
  emit('token', '')
  error.value = ''
  isLoading.value = true
  try {
    turnstile = await loadTurnstile()
  } catch {
    if (!isGone) fail('无法连接 Cloudflare，请检查网络后重试。')
    return
  }
  const element = container.value
  if (isGone || !element) return
  isLoading.value = false
  widgetId = turnstile.render(element, {
    sitekey: props.siteKey,
    theme: document.documentElement.dataset.scheme === 'dark' ? 'dark' : 'light',
    language: 'zh-cn',
    size: element.clientWidth < MIN_WIDTH ? 'compact' : 'flexible',
    retry: 'never',
    callback: (token) => emit('token', token),
    'expired-callback': () => emit('token', ''),
    'error-callback': (code) => {
      const { message, isSetup } = describeTurnstileError(String(code))
      fail(isSetup && !props.setup ? `${message}请联系管理员。` : message)
      return true
    },
    'unsupported-callback': () => fail('当前的客户端不支持真人验证，请更新 Telegram 后重试。'),
  })
}

onMounted(start)
onBeforeUnmount(() => {
  isGone = true
  remove()
})
defineExpose({ fail, restart: start })
</script>

<template>
  <div class="check">
    <div v-show="!error" ref="container" class="check__widget" />
    <div v-if="isLoading" class="check__status" role="status">
      <LoaderCircle class="spin" :size="22" aria-hidden="true" />正在加载真人验证…
    </div>
    <div v-else-if="error" class="check__error" role="alert">
      <p>{{ error }}</p>
      <button type="button" class="button button--plain button--small" @click="start">重新验证</button>
    </div>
  </div>
</template>

<style scoped>
.check {
  display: grid;
  align-content: center;
  min-height: 97px;
  padding: 16px var(--cell-x);
}

.check__widget {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  justify-items: center;
}

.check__widget :deep(> *) {
  width: 100%;
}

.check__status {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--muted);
  font-size: 0.9375rem;
}

.check__error {
  display: grid;
  gap: 12px;
  justify-items: center;
  font-size: 0.9375rem;
  text-align: center;
  text-wrap: pretty;
}
</style>
