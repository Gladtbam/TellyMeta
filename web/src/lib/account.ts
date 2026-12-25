import type { Schemas } from '@/api/client'
import type { MediaAccount, UserInfo } from '@/api/types'
import { formatBytes, formatDate, formatDuration, formatPercent } from './format'

export type Tone = 'ok' | 'warn' | 'danger' | 'info' | 'neutral'

export type ServerBlock = Schemas['ServerBlockDto']['reason']

/** 本地状态正常，但账号在媒体服务器上被停用。 */
const SERVER_BLOCKS: Record<ServerBlock, string> = {
  login_locked: '登录锁定',
  disabled: '服务器停用',
}

export function accountTone(account: MediaAccount, block = account.server_block): Tone {
  return isRestricted(account) || block ? 'danger' : 'ok'
}

/** 存在任一本地停用原因，账号无法登录和播放。 */
export function isRestricted(account: MediaAccount): boolean {
  return (
    account.is_admin_suspended ||
    account.is_security_locked ||
    account.is_banned ||
    account.is_traffic_suspended
  )
}

export type AccountState = Schemas['UserLookupAccountDto']['state']

export const ACCOUNT_STATES: Record<AccountState, { label: string; tone: Tone }> = {
  active: { label: '正常', tone: 'ok' },
  admin_suspended: { label: '管理员停用', tone: 'danger' },
  expired: { label: '已过期', tone: 'danger' },
  traffic_suspended: { label: '超流停用', tone: 'danger' },
  security_locked: { label: '安全锁定', tone: 'danger' },
}

/** 接口文案以表情开头供 Bot 消息使用，徽标已有状态圆点，仅保留文字。 */
export function accountStatus(account: MediaAccount, block = account.server_block): string {
  if (block && !isRestricted(account)) return SERVER_BLOCKS[block]
  return account.status_text.replace(/^[^\p{L}\p{N}]+/u, '')
}

export function accountExpiry(account: MediaAccount): string {
  return account.is_admin_bound ? '长期有效' : formatDate(account.expires_at)
}

/** 观看度百分比：优先采用后端结果，未达标时最高显示 99.9% 以免误判。 */
export function watchPercent(account: MediaAccount): number {
  if (!account.watch_time_renewal_open) return 0
  const reported = account.watch_time_progress_percent
  if (reported !== null && reported !== undefined && Number.isFinite(reported)) {
    return Math.max(0, Math.min(100, reported))
  }
  if (account.watch_time_renewal_eligible) return 100
  const threshold = account.watch_time_renewal_threshold_seconds
  const current = account.cycle_watch_time_seconds
  if (threshold <= 0 || current <= 0) return 0
  if (current >= threshold) return 100
  return Math.min(99.9, Math.floor((current * 1000) / threshold) / 10)
}

export function watchStatusText(account: MediaAccount): string {
  const remaining = account.watch_time_renewal_threshold_seconds - account.cycle_watch_time_seconds
  if (account.watch_time_renewal_open && !account.watch_time_renewal_eligible && remaining > 0) {
    return `再观看 ${formatDuration(remaining)}即可免费续期`
  }
  if (account.watch_time_renewal_status_text) return account.watch_time_renewal_status_text
  return account.watch_time_renewal_open
    ? `观看度 ${formatPercent(watchPercent(account))}`
    : '当前服务器未开放保活续期'
}

/** 已开启但条件失效时仍需展示开关，便于用户关闭。 */
export function showsAutoRenew(account: MediaAccount): boolean {
  return account.auto_renew_open || account.auto_renew
}

export function autoRenewHint(account: MediaAccount): string {
  const byWatch = account.watch_time_renewal_open
  const byPoints = account.can_points_renew
  if (byWatch && byPoints) {
    return '到期时优先按观看度 100% 免费续期，未达标则自动消耗积分续期。'
  }
  if (byWatch) return '到期时若本周期观看度达 100%，将自动免费续期。'
  if (byPoints) return '到期时自动消耗积分续期，积分不足则过期封禁。'
  return '当前服务器未开放可自动触发的续期条件，开启后暂不生效。'
}

export function hasTraffic(account: MediaAccount): boolean {
  return (
    account.enable_traffic ||
    account.traffic_pack_bytes > 0 ||
    account.cycle_traffic_adjustment_bytes !== 0 ||
    account.is_traffic_suspended
  )
}

/** 本周期流量说明：配额、调额、采集与停用状态。 */
export function trafficNote(account: MediaAccount): string {
  const parts: string[] = []
  if (!account.enable_traffic) parts.push('当前未开启采集')
  const adjustment = account.cycle_traffic_adjustment_bytes
  if (adjustment !== 0) {
    parts.push(`含当期临时调额 ${adjustment > 0 ? '+' : '-'}${formatBytes(Math.abs(adjustment))}`)
  }
  if (account.is_traffic_suspended) parts.push('已超流停用')
  return parts.join(' · ')
}

export function trafficPercent(account: MediaAccount): number | null {
  if (!account.enable_traffic || account.traffic_quota_bytes <= 0) return null
  return Math.min(100, (account.cycle_traffic_bytes / account.traffic_quota_bytes) * 100)
}

/** 基础配额剩余；不限流时返回 null。 */
export function trafficRemaining(account: MediaAccount): number | null {
  if (account.traffic_quota_bytes <= 0) return null
  return (
    account.traffic_remaining_bytes ??
    Math.max(0, account.traffic_quota_bytes - account.cycle_traffic_bytes)
  )
}

/** 各体系开关对个人数据可见性的影响，个人中心与管理员用户卡片共用。 */
export function visibleStats(user: UserInfo) {
  return {
    points: user.enable_points,
    checkin: user.enable_points && user.enable_points_checkin,
    renewCost: user.enable_points && (user.enable_points_renew || user.enable_points_register),
    watchTime: user.enable_watch_time,
  }
}
