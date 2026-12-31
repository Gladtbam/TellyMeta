import type { Schemas } from '@/api/client'
import { showDialog, showResult } from './feedback'

/**
 * 展示重置密码、生成激活码等敏感操作的结果。
 * 私聊未送达时接口仅此一次返回明文，必须停留在界面上并允许复制。
 */
export function showCredentialResult(result: Schemas['ToggleResponse'], fallback: string): void {
  if (result.one_time_result) {
    void showDialog(result.message || result.one_time_result, {
      title: '请立即保存',
      copyText: result.one_time_result,
    })
  } else {
    showResult(result.message, fallback)
  }
}

/** 展示抽奖或盲盒得到的激活码，关闭弹窗后返回。 */
export const showPrizeCode = (title: string, { code, message }: { code: string; message: string }) =>
  showDialog(`${code}\n\n${message}`, { title, copyText: code })
