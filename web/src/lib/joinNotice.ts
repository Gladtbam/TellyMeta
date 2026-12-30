import type { SystemConfig } from '@/api/types'

const OPENED_LINK_KEY = 'join-notice-link'

/** 打开 Telegram 链接时，旧版客户端会关闭小程序，因此记下已打开过的链接。 */
export function rememberOpenedLink(url: string): void {
  try {
    localStorage.setItem(OPENED_LINK_KEY, url)
  } catch {
    // 部分 WebView 禁用了本地存储，只影响重新进入页面的情况
  }
}

export function wasLinkOpened(url: string): boolean {
  try {
    return localStorage.getItem(OPENED_LINK_KEY) === url
  } catch {
    return false
  }
}

/** 把正文拆成普通文字与网址，以便网址可以点击。 */
export function splitLinks(text: string): { text: string; url?: string }[] {
  return text
    .split(/(https?:\/\/[^\s<>"'，。；：！？、（）【】「」《》]+)/)
    .filter(Boolean)
    .map((part) => (/^https?:\/\//.test(part) ? { text: part, url: part } : { text: part }))
}

/** 设置页显示的须知状态。 */
export function describeJoinNotice(system: SystemConfig): string {
  if (!system.join_notice_enabled) return '未启用'
  return [
    system.join_notice_text ? '' : '只有链接',
    system.join_notice_seconds ? `至少阅读 ${system.join_notice_seconds} 秒` : '不限时长',
    system.join_notice_question ? '1 道题' : '',
  ]
    .filter(Boolean)
    .join(' · ')
}
