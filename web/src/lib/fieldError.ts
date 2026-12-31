import { ref } from 'vue'

type Control = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement

function describe(el: Control): string {
  const { validity } = el
  const { min, max } = el as HTMLInputElement
  if (validity.valueMissing) return '请填写此项'
  if (validity.badInput) return '请输入有效的数字'
  if (validity.rangeUnderflow) return `不能小于 ${min}`
  if (validity.rangeOverflow) return `不能大于 ${max}`
  if (validity.stepMismatch) {
    const { step } = el as HTMLInputElement
    return step === '1' ? '请输入整数' : `请按 ${step} 的间隔填写`
  }
  if (validity.typeMismatch) return '格式不正确，请填写完整地址'
  return el.validationMessage
}

/** 用中文就地展示浏览器原生校验结果，提交失败时提示，修改后清除。 */
export function useFieldError() {
  const error = ref('')
  return {
    error,
    onInvalid(event: Event) {
      event.preventDefault()
      error.value = describe(event.target as Control)
    },
    clearError() {
      error.value = ''
    },
  }
}

/** 供 `TextField` 的 `validate` 使用：限制字数，并说明现在有多少字。 */
export const maxLength = (limit: number) => (value: string) =>
  value.trim().length > limit ? `最多 ${limit} 个字，现在有 ${value.trim().length} 个` : ''
