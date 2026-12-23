import { reactive, shallowRef } from 'vue'
import { errorMessage } from '@/api/client'
import { haptic } from './telegram'

export interface DialogChoice {
  id: string
  label: string
  kind?: 'primary' | 'danger' | 'plain'
}

export interface DialogRequest {
  title?: string
  message: string
  choices: DialogChoice[]
  /** 可一键复制的内容，例如仅展示一次的密码或激活码。 */
  copyText?: string
  resolve: (choice: string | null) => void
}

/** 正在排队的对话框，界面只展示第一个。 */
export const dialogQueue = reactive<DialogRequest[]>([])

function open(request: Omit<DialogRequest, 'resolve'>): Promise<string | null> {
  // 收起上一次操作的提示，避免与对话框内容混淆
  toast.value = null
  return new Promise((resolve) => {
    dialogQueue.push({ ...request, resolve })
  })
}

export async function showDialog(
  message: string,
  options: { title?: string; copyText?: string } = {},
): Promise<void> {
  await open({ message: toPlainText(message), ...options, choices: [{ id: 'ok', label: '知道了', kind: 'primary' }] })
}

export async function confirmDialog(options: {
  title: string
  message?: string
  confirmText?: string
  danger?: boolean
}): Promise<boolean> {
  const choice = await open({
    title: options.title,
    message: options.message ?? '',
    choices: [
      { id: 'cancel', label: '取消', kind: 'plain' },
      {
        id: 'ok',
        label: options.confirmText ?? '确认',
        kind: options.danger ? 'danger' : 'primary',
      },
    ],
  })
  return choice === 'ok'
}

export async function chooseDialog(options: {
  title: string
  message: string
  choices: DialogChoice[]
}): Promise<string | null> {
  const choice = await open({
    ...options,
    choices: [...options.choices, { id: 'cancel', label: '取消', kind: 'plain' }],
  })
  return choice === 'cancel' ? null : choice
}

export const toast = shallowRef<{ message: string; key: number } | null>(null)
let toastTimer = 0

export function showToast(message: string): void {
  window.clearTimeout(toastTimer)
  toast.value = { message, key: Date.now() }
  toastTimer = window.setTimeout(() => {
    toast.value = null
  }, 2600)
}

/** 接口文案与 Bot 消息共用 Markdown 格式，去除标记及其用于转义的零宽空格。 */
function toPlainText(message: string): string {
  return message
    .replace(/\*\*([\s\S]+?)\*\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\[([^\]]+)\]\((?:tg|https?):[^)\s]*\)/g, '$1')
    .replaceAll('\u200b', '')
    .trim()
}

/** 展示操作结果：短句用轻提示，长文本用对话框以便读完。 */
export function showResult(message: string | null | undefined, fallback: string): void {
  haptic.success()
  const text = toPlainText(message || fallback)
  if (text.length <= 36 && !text.includes('\n')) showToast(text)
  else void showDialog(text)
}

export function showError(error: unknown): void {
  haptic.error()
  void showDialog(errorMessage(error), { title: '操作未完成' })
}

export async function copyText(text: string, notice = '已复制'): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // 部分 WebView 未开放剪贴板 API
    const area = document.createElement('textarea')
    area.value = text
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.append(area)
    area.select()
    document.execCommand('copy')
    area.remove()
  }
  haptic.select()
  showToast(notice)
}
