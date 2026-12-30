import type { SystemConfig } from '@/api/types'

export const COMMAND_FILTER_LABELS: Record<SystemConfig['command_filter_mode'], string> = {
  off: '不限制',
  blacklist: '黑名单',
  whitelist: '白名单',
}

/** 名单每行一条，返回条数。 */
export const countLines = (list: string) => list.split('\n').filter((line) => line.trim()).length

/** 设置首页显示的过滤状态。 */
export function describeGroupFilter(system: SystemConfig): string {
  const mode = system.command_filter_mode
  const unscored = countLines(system.unscored_messages)
  const messages = countLines(system.blocked_messages) + countLines(system.blocked_keywords)
  const parts = [
    mode === 'off' ? '' : `指令${COMMAND_FILTER_LABELS[mode]} ${countLines(system[`command_${mode}`])} 条`,
    messages ? `消息黑名单 ${messages} 条` : '',
    unscored ? `不计积分 ${unscored} 条` : '',
  ]
  return parts.filter(Boolean).join(' · ') || '未启用'
}
