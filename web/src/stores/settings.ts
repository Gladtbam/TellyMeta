import { type ComputedRef, computed, watch } from 'vue'
import { call } from '@/api/client'
import type { SystemConfig } from '@/api/types'
import { showDialog, showResult } from '@/lib/feedback'
import { mergeChanges, useForm } from '@/lib/form'
import { createResource } from '@/lib/resource'

/** 管理员设置数据，由各设置页共用。 */
export const settings = {
  system: createResource(() => call('get', '/api/settings/system')),
  servers: createResource(() => call('get', '/api/settings/servers')),
  routes: createResource(() => call('get', '/api/settings/notification_routes')),
  securityLock: createResource(() => call('get', '/api/settings/security_lock')),
}

export type SystemSwitchKey = {
  [K in keyof SystemConfig]: SystemConfig[K] extends boolean ? K : never
}[keyof SystemConfig] &
  `enable_${string}`

/** 系统配置；设置页外壳保证其加载完成后才渲染子页面。 */
export function useSystem(): ComputedRef<SystemConfig> {
  return computed(() => settings.system.data.value as SystemConfig)
}

/** 这些结果影响到已有账号或尚未真正生效，需要管理员读到。 */
const NOTABLE_RESULT = /解除|释放|解封|暂不会实际生效|失败/

export async function toggleSystemSwitch(key: SystemSwitchKey): Promise<void> {
  const result = await call('post', '/api/settings/system/{key}/toggle', { path: { key } })
  const system = settings.system.data.value
  if (system && typeof result.new_state === 'boolean') system[key] = result.new_state
  if (result.message && NOTABLE_RESULT.test(result.message)) void showDialog(result.message)
  // 小游戏等功能的可用状态依赖其他开关
  void settings.system.load()
}

/** 基于系统配置的设置表单：只提交改过的内容，保存后重新读取，未修改时跟随最新配置。 */
export function useSystemForm<T extends object>(
  pick: (system: SystemConfig) => T,
  submit: (form: T) => Promise<{ message?: string | null }>,
) {
  const system = useSystem()
  const state = useForm(pick(system.value), async (form, saved) => {
    const latest = pick(await call('get', '/api/settings/system'))
    const result = await submit(mergeChanges(form, saved, latest))
    void settings.system.load()
    showResult(result.message, '已保存')
  })
  watch(system, (next) => {
    if (!state.dirty) state.reset(pick(next))
  })
  return state
}
