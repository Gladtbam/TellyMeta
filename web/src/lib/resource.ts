import { type Ref, ref } from 'vue'
import { errorMessage } from '@/api/client'

export interface Resource<T> {
  data: Ref<T | null>
  error: Ref<string>
  loading: Ref<boolean>
  load: () => Promise<void>
}

/** 可重复加载的数据源：重新加载时保留旧数据，并忽略过期响应。 */
export function createResource<T>(loader: () => Promise<T>): Resource<T> {
  const data = ref(null) as Ref<T | null>
  const error = ref('')
  const loading = ref(false)
  let latest = 0

  async function load() {
    const current = ++latest
    loading.value = true
    try {
      const result = await loader()
      if (current !== latest) return
      data.value = result
      error.value = ''
    } catch (e) {
      if (current === latest) error.value = errorMessage(e)
    } finally {
      if (current === latest) loading.value = false
    }
  }

  return { data, error, loading, load }
}
