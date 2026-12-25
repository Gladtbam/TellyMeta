import { computed } from 'vue'
import { call } from '@/api/client'
import { createResource } from '@/lib/resource'

/** 当前用户数据，由个人中心、账号详情、求片与通知页共用。 */
export const me = createResource(() => call('get', '/api/miniapp/me'))

export const activeDiscount = computed(() => {
  const discount = me.data.value?.points_discount
  return discount?.active ? discount : null
})

/** 本人在媒体服务器上被停用的账号；需要逐台查询，较慢或失败时不影响其他内容。 */
export const serverBlocks = createResource(() => call('get', '/api/miniapp/server_blocks'))

export function findServerBlock(serverId: number) {
  return serverBlocks.data.value?.find((block) => block.server_id === serverId)?.reason ?? null
}

export function findAccount(serverId: number) {
  return me.data.value?.media_accounts.find((account) => account.server_id === serverId) ?? null
}
