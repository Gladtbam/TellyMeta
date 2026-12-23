import type { LeaderboardBoard, LeaderboardPeriod } from '@/api/types'
import { formatDuration } from './format'

interface BoardInfo {
  label: string
  /** 可选的统计范围，第一个为默认值。 */
  periods: LeaderboardPeriod[]
  format: (value: number) => string
  note?: string
}

export const BOARDS: Record<LeaderboardBoard, BoardInfo> = {
  points: {
    label: '积分',
    periods: ['total'],
    format: (value) => `${value} 积分`,
    note: '按当前持有的积分排名。',
  },
  watch_time: {
    label: '观看时长',
    periods: ['week', 'month', 'total'],
    format: formatDuration,
    note: '全部媒体服务器合计。',
  },
  checkin: { label: '签到', periods: ['streak', 'total'], format: (value) => `${value} 天` },
  games: {
    label: '小游戏',
    periods: ['week', 'month', 'total'],
    format: (value) => `${value} 次`,
    note: '按获奖次数排名。',
  },
}

export const PERIODS: Record<LeaderboardPeriod, string> = {
  week: '本周',
  month: '本月',
  total: '累计',
  streak: '连续',
}

/** 周一到周日，下标与后端的星期编号一致。 */
export const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
