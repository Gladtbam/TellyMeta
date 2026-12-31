import { computed } from 'vue'
import type { BlindBox, BoxPrizeKind, GiveawayAudience, Lottery, PrizeKind, PrizeStatus, RedPacket } from '@/api/types'
import { settings } from '@/stores/settings'
import type { Tone } from './account'
import { SERVER_TYPE_LABELS } from './server'

type Badge = { label: string; tone: Tone }

export const AUDIENCES: { value: GiveawayAudience; label: string }[] = [
  { value: 'all', label: '所有群成员' },
  { value: 'media', label: '有可用媒体账号的成员' },
]

export const RED_PACKET_STATUS: Record<RedPacket['status'], Badge> = {
  active: { label: '进行中', tone: 'info' },
  drawing: { label: '进行中', tone: 'info' },
  finished: { label: '已抢完', tone: 'neutral' },
  expired: { label: '已到期', tone: 'neutral' },
  cancelled: { label: '已结束', tone: 'neutral' },
}

export const LOTTERY_STATUS: Record<Lottery['status'], Badge> = {
  active: { label: '进行中', tone: 'info' },
  drawing: { label: '正在开奖', tone: 'warn' },
  finished: { label: '已开奖', tone: 'neutral' },
  expired: { label: '已结束', tone: 'neutral' },
  cancelled: { label: '已取消', tone: 'neutral' },
}

export const PRIZE_STATUS: Record<PrizeStatus, Badge> = {
  pending: { label: '等待发放', tone: 'info' },
  delivering: { label: '正在发放', tone: 'info' },
  delivered: { label: '已发放', tone: 'ok' },
  manual: { label: '待管理员发放', tone: 'warn' },
  failed: { label: '发放失败', tone: 'danger' },
}

export const BLIND_BOX_STATUS: Record<BlindBox['status'], Badge> = {
  waiting: { label: '等待打开', tone: 'info' },
  delivering: { label: '正在发放', tone: 'info' },
  opened: { label: '已打开', tone: 'ok' },
  failed: { label: '等待管理员核对', tone: 'warn' },
  refunded: { label: '已退回积分', tone: 'neutral' },
}

type Amount = { label: string; unit: string; min: number; max: number; initial: number }

/** 奖品类型；`amount` 说明数量的含义，缺省表示不需要填写。 */
export const PRIZE_KINDS: Record<PrizeKind, { label: string; amount?: Amount }> = {
  points: { label: '积分', amount: { label: '每份积分', unit: '积分', min: 1, max: 1_000_000, initial: 50 } },
  signup_code: { label: '注册码' },
  renew_code: { label: '续期码' },
  extend: { label: '延长有效期', amount: { label: '延长时间', unit: '天', min: 1, max: 365, initial: 30 } },
  traffic: {
    label: '流量包',
    amount: { label: '相当于单份流量包', unit: '%', min: 10, max: 1000, initial: 100 },
  },
  custom: { label: '自定义奖品' },
}

/** 盲盒里可以放的内容；与抽奖相同的奖品使用同样的数量范围。 */
export const BOX_PRIZE_KINDS: Record<BoxPrizeKind, { label: string; amount?: Amount }> = {
  points: PRIZE_KINDS.points,
  signup_code: PRIZE_KINDS.signup_code,
  renew_code: PRIZE_KINDS.renew_code,
  extend: PRIZE_KINDS.extend,
  traffic: PRIZE_KINDS.traffic,
  empty: { label: '空盒' },
  penalty: { label: '扣分', amount: { label: '扣除积分', unit: '积分', min: 1, max: 1_000_000, initial: 5 } },
}

export const needsServer = (kind: PrizeKind | BoxPrizeKind) => kind === 'signup_code' || kind === 'renew_code'
/** 只有媒体账号才能使用的奖品。 */
export const needsAccount = (kind: PrizeKind) => kind === 'extend' || kind === 'traffic'

/** 能发激活码的媒体服务器选项。 */
export function useCodeServers() {
  const { servers } = settings
  void servers.load()
  return computed(() =>
    (servers.data.value ?? [])
      .filter(({ server_type: type, is_enabled }) => is_enabled && (type === 'emby' || type === 'jellyfin'))
      .map(({ id, name, server_type }) => ({
        value: id,
        label: `${name}（${SERVER_TYPE_LABELS[server_type] ?? server_type}）`,
      })),
  )
}

export const maxLength = (limit: number) => (value: string) =>
  value.trim().length > limit ? `最多 ${limit} 个字，现在有 ${value.trim().length} 个` : ''
