import { nextTick, onScopeDispose, ref, type Ref, watch } from 'vue'
import { pushBackHandler } from './telegram'

/** 当前打开的弹层数量；大于 0 时页面主体不可聚焦、不可滚动。 */
export const overlayCount = ref(0)

/** 统一处理弹层的返回键、焦点进出与背景锁定。 */
export function useOverlay(
  isOpen: () => boolean,
  panel: Ref<HTMLElement | null>,
  close: () => void,
): void {
  let release: (() => void) | null = null

  function teardown() {
    release?.()
    release = null
  }

  watch(
    isOpen,
    async (open) => {
      if (!open) return teardown()
      const previousFocus = document.activeElement as HTMLElement | null
      const removeBackHandler = pushBackHandler(close)
      overlayCount.value += 1
      release = () => {
        removeBackHandler()
        overlayCount.value -= 1
        // 等背景恢复可聚焦后再归还焦点
        void nextTick(() => previousFocus?.focus?.({ preventScroll: true }))
      }
      await nextTick()
      panel.value?.focus({ preventScroll: true })
    },
    { immediate: true },
  )
  onScopeDispose(teardown)
}
