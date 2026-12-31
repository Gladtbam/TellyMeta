import type { GiveawayAudience, Lottery, PrizeKind, PrizeStatus, RedPacket } from '@/api/types'
import type { Tone } from './account'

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

/** 奖品类型；`amount` 说明数量的含义，缺省表示不需要填写。 */
export const PRIZE_KINDS: Record<
  PrizeKind,
  { label: string; amount?: { label: string; unit: string; min: number; max: number; initial: number } }
> = {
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

export const needsServer = (kind: PrizeKind) => kind === 'signup_code' || kind === 'renew_code'
/** 只有媒体账号才能使用的奖品。 */
export const needsAccount = (kind: PrizeKind) => kind === 'extend' || kind === 'traffic'

export const maxLength = (limit: number) => (value: string) =>
  value.trim().length > limit ? `最多 ${limit} 个字，现在有 ${value.trim().length} 个` : ''
