import { computed, onScopeDispose, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import { confirmDialog, showError } from './feedback'
import { setClosingConfirmation } from './telegram'

const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value))

/** 设置表单：跟踪未保存的修改，离开页面或关闭小程序前提醒。 */
export function useForm<T extends object>(
  initial: T,
  submit: (form: T, saved: T) => Promise<void>,
) {
  const form = reactive(clone(initial)) as T
  const baseline = ref(clone(initial)) as { value: T }
  const saving = ref(false)
  const dirty = computed(() => JSON.stringify(form) !== JSON.stringify(baseline.value))

  /** 以新值作为“已保存”状态；不传参数时放弃当前修改。 */
  function reset(next?: T) {
    if (next) baseline.value = clone(next)
    Object.assign(form, clone(baseline.value))
  }

  /** 提交当前内容并以其作为新的“已保存”状态；返回是否成功。 */
  async function save(): Promise<boolean> {
    if (saving.value) return false
    saving.value = true
    const snapshot = clone(form)
    try {
      await submit(snapshot, clone(baseline.value))
      baseline.value = snapshot
      return true
    } catch (e) {
      showError(e)
      return false
    } finally {
      saving.value = false
    }
  }

  watch(dirty, setClosingConfirmation)
  onScopeDispose(() => setClosingConfirmation(false))
  onBeforeRouteLeave(async () => {
    if (!dirty.value) return true
    return confirmDialog({
      title: '放弃未保存的修改？',
      message: '离开后，本页刚才的修改不会保留。',
      confirmText: '放弃修改',
      danger: true,
    })
  })

  return reactive({ form, dirty, saving, reset, save })
}

/** 以最新内容为准，只套用用户改过的字段，避免用打开页面时的旧值覆盖别人刚保存的修改。 */
export function mergeChanges<T extends object>(form: T, saved: T, latest: T): T {
  const merged = { ...latest }
  for (const key of Object.keys(form) as (keyof T)[]) {
    if (JSON.stringify(form[key]) !== JSON.stringify(saved[key])) merged[key] = form[key]
  }
  return merged
}

/** 校验容器内的全部控件；不通过时聚焦第一个出错项并返回该元素。 */
export function findInvalidControl(root: HTMLElement): HTMLElement | null {
  let first: HTMLElement | null = null
  for (const control of root.querySelectorAll<HTMLInputElement>('input, select, textarea')) {
    if (!control.checkValidity() && !first) first = control
  }
  return first
}
