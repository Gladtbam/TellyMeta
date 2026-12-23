import type { MediaIssue, MediaIssueKind } from '@/api/types'
import type { Tone } from './account'

export const ISSUE_KINDS: Record<MediaIssueKind, string> = {
  subtitle: '字幕缺失或错误',
  av_sync: '音画不同步',
  video: '画面异常',
  audio: '声音异常',
  missing: '缺集或无法播放',
  other: '其他问题',
}

export const ISSUE_STATUS: Record<MediaIssue['status'], { label: string; tone: Tone }> = {
  open: { label: '待处理', tone: 'info' },
  resolved: { label: '已修复', tone: 'ok' },
  declined: { label: '不处理', tone: 'neutral' },
}
