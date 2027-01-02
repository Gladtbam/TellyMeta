import { computed, onScopeDispose, type Ref, ref } from 'vue'
import { errorMessage } from '@/api/client'
import type { GameRound } from '@/api/types'
import { useAction } from './action'
import { createResource } from './resource'
import { haptic } from './telegram'

// 服务器与手机的时间略有差别，到点后稍等片刻再读取结果
const RESULT_DELAY = 1500

/**
 * 在小程序中进行的一局小游戏：题目、倒计时，以及页面顶部的提示。
 * 时间到时自动重新加载，显示最终结果。
 *
 * @param fetchRound 加载题目；参数为已经显示的一局，第一次加载时为 null。
 */
export function useGameRound<T extends GameRound>(fetchRound: (current: T | null) => Promise<T>) {
  const now = ref(Date.now())
  const endsAt = ref(0)
  const submitError = ref('')
  let resultTimer = 0

  const resource = createResource<T>(async () => {
    const next = await fetchRound(round.value)
    now.value = Date.now()
    endsAt.value = now.value + next.remaining_seconds * 1000
    window.clearTimeout(resultTimer)
    if (next.status === 'active') {
      resultTimer = window.setTimeout(resource.load, next.remaining_seconds * 1000 + RESULT_DELAY)
    }
    return next
  })
  const round: Ref<T | null> = resource.data

  const ticker = window.setInterval(() => (now.value = Date.now()), 500)
  onScopeDispose(() => {
    window.clearInterval(ticker)
    window.clearTimeout(resultTimer)
  })

  const remaining = computed(() => Math.max(0, Math.ceil((endsAt.value - now.value) / 1000)))
  const active = computed(
    () => round.value?.status === 'active' && !round.value.already_won && remaining.value > 0,
  )

  const banner = computed(() => {
    const current = round.value
    if (!current) return null
    if (current.already_won) {
      return current.my_pending_claim
        ? {
            ok: false,
            text: `你已获奖（${current.my_reward_summary}），但激活码私聊未送达。请先向机器人发送 /start，再到主群的游戏卡片点击补领。`,
          }
        : { ok: true, text: `恭喜获奖：${current.my_reward_summary}` }
    }
    if (current.status !== 'active') return { ok: false, text: '本局已结束。' }
    if (remaining.value <= 0) return { ok: false, text: '时间到，正在公布结果…' }
    if (submitError.value) return { ok: false, text: submitError.value }
    return current.no_reward_reason ? { ok: false, text: current.no_reward_reason } : null
  })

  const { busy, run } = useAction()
  /** 提交答案；答错的原因显示在页面顶部，之后都重新加载榜单与剩余次数。 */
  const submit = (send: () => Promise<unknown>) =>
    run('submit', async () => {
      let problem = ''
      try {
        await send()
        haptic.success()
      } catch (e) {
        haptic.error()
        problem = errorMessage(e)
      }
      await resource.load()
      submitError.value = problem
      // 结果显示在顶部，提交按钮在底部时可能看不到
      window.scrollTo({ top: 0, behavior: 'smooth' })
    })

  return { ...resource, round, now, remaining, active, banner, submitError, busy, submit }
}
