import { ref } from 'vue'
import { showError } from './feedback'

/**
 * 跟踪一组互斥操作的执行状态：执行期间忽略重复触发，失败时统一提示。
 * `busy` 为当前操作的标识，用于在对应按钮上显示进度。
 */
export function useAction<K extends string = string>() {
  const busy = ref<K | null>(null)

  async function run(key: K, task: () => Promise<void>): Promise<void> {
    if (busy.value !== null) return
    busy.value = key as never
    try {
      await task()
    } catch (e) {
      showError(e)
    } finally {
      busy.value = null
    }
  }

  return { busy, run }
}
