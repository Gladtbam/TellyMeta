import { computed } from 'vue'
import { call } from '@/api/client'
import { createResource } from '@/lib/resource'

/** 当前用户数据，由个人中心、账号详情、求片与通知页共用。 */
export const me = createResource(() => call('get', '/api/miniapp/me'))

export const activeDiscount = computed(() => {
  const discount = me.data.value?.points_discount
  return discount?.active ? discount : null
})

export function findAccount(serverId: number) {
  return me.data.value?.media_accounts.find((account) => account.server_id === serverId) ?? null
}
