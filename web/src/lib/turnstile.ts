import type { SystemConfig } from '@/api/types'

const SCRIPT_URL = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'
const LOAD_TIMEOUT = 15_000

interface TurnstileOptions {
  sitekey: string
  theme: 'light' | 'dark'
  language: string
  size: 'flexible' | 'compact'
  retry: 'auto' | 'never'
  callback(token: string): void
  'expired-callback'(): void
  'error-callback'(code: string): boolean
  'unsupported-callback'(): void
}

export interface Turnstile {
  render(container: HTMLElement, options: TurnstileOptions): string | undefined
  remove(widgetId: string): void
}

const current = () => (window as { turnstile?: Turnstile }).turnstile

let loading: Promise<Turnstile> | null = null

/** 加载 Cloudflare 的真人验证组件；只在需要验证的页面加载，失败后可以再次调用。 */
export function loadTurnstile(): Promise<Turnstile> {
  loading ??= new Promise<Turnstile>((resolve, reject) => {
    const script = document.createElement('script')
    const fail = () => {
      script.remove()
      loading = null
      reject(new Error('无法连接 Cloudflare'))
    }
    const timer = window.setTimeout(fail, LOAD_TIMEOUT)
    script.src = SCRIPT_URL
    script.async = true
    script.onerror = () => {
      window.clearTimeout(timer)
      fail()
    }
    script.onload = () => {
      window.clearTimeout(timer)
      const turnstile = current()
      if (turnstile) resolve(turnstile)
      else fail()
    }
    document.head.append(script)
  })
  return loading
}

/**
 * 说明组件报告的错误。代码见
 * https://developers.cloudflare.com/turnstile/troubleshooting/client-side-errors/error-codes/
 */
export function describeTurnstileError(code: string): { message: string; isSetup: boolean } {
  if (/^(1101|40002|40007)/.test(code)) return { message: '站点密钥不正确或已停用。', isSetup: true }
  if (code.startsWith('110200')) {
    return { message: `没有在 Cloudflare 中把 ${window.location.hostname} 加入主机名。`, isSetup: true }
  }
  return { message: '没能完成验证，请检查网络，或关闭代理后重试。', isSetup: false }
}

/** 设置页显示的真人验证状态。 */
export const describeHumanCheck = (system: SystemConfig): string =>
  system.turnstile_site_key ? '已启用 · 入群和抢注册名额时使用' : '未启用 · 入群时使用图片验证码'
