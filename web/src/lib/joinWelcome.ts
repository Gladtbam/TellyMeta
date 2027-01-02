import type { SystemConfig } from '@/api/types'

const MUTE_LENGTH = '{禁言时长}'
/** 欢迎内容中可以使用的变量，以及预览时代替它们的文字。 */
export const WELCOME_VARIABLES = ['{昵称}', '{群名}', MUTE_LENGTH]

/** 用能整除的最大单位表示时长，与欢迎消息中的写法一致。 */
export function describeMinutes(minutes: number): string {
  if (minutes % 1440 === 0) return `${minutes / 1440} 天`
  return minutes % 60 === 0 ? `${minutes / 60} 小时` : `${minutes} 分钟`
}

export const describeMute = (minutes: number) => (minutes ? describeMinutes(minutes) : '不禁言')

/** 设置页显示的当前状态。 */
export function describeJoinWelcome(system: SystemConfig): string {
  const mute = system.join_mute_minutes
  return [
    system.join_welcome_enabled ? '发送欢迎消息' : '不发送欢迎消息',
    mute ? `禁言 ${describeMinutes(mute)}` : '不禁言',
  ].join(' · ')
}

/** 按发送时的规则生成预览，只识别粗体与链接。 */
export function previewWelcome(
  text: string,
  muteMinutes: number,
): { text: string; isBold: boolean; isLink: boolean }[] {
  return text
    .split('\n')
    .filter((line) => muteMinutes || !line.includes(MUTE_LENGTH))
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
    .replaceAll('{昵称}', '[小明](#)')
    .replaceAll('{群名}', '示例群')
    .replaceAll(MUTE_LENGTH, describeMinutes(muteMinutes))
    .split('**')
    .flatMap((part, index) =>
      part
        .split(/(\[[^\][]+\]\([^)\s]+\))/)
        .filter(Boolean)
        .map((piece) => {
          const label = /^\[(.+)\]\(/.exec(piece)?.[1]
          return { text: label ?? piece, isBold: index % 2 === 1, isLink: label !== undefined }
        }),
    )
}
