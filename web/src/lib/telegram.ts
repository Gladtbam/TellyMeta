interface TelegramUser {
  id: number
  first_name: string
  last_name?: string
  username?: string
  photo_url?: string
}

interface WebApp {
  initData: string
  initDataUnsafe: { user?: TelegramUser; start_param?: string }
  colorScheme: 'light' | 'dark'
  isVersionAtLeast(version: string): boolean
  ready(): void
  expand(): void
  close(): void
  openLink(url: string): void
  openTelegramLink(url: string): void
  onEvent(event: string, handler: () => void): void
  setHeaderColor(color: string): void
  setBackgroundColor(color: string): void
  setBottomBarColor(color: string): void
  enableClosingConfirmation(): void
  disableClosingConfirmation(): void
  BackButton: { show(): void; hide(): void; onClick(handler: () => void): void }
  HapticFeedback: {
    impactOccurred(style: 'light' | 'medium'): void
    notificationOccurred(type: 'success' | 'error' | 'warning'): void
    selectionChanged(): void
  }
}

/** Telegram 官方 SDK；直接用浏览器打开页面时也存在，但 `initData` 为空。 */
export const tg = (window as { Telegram?: { WebApp?: WebApp } }).Telegram?.WebApp

export const telegramUser = tg?.initDataUnsafe?.user
export const isInTelegram = Boolean(tg?.initData)

const supports = (version: string) => tg?.isVersionAtLeast?.(version) ?? false

/** 初始化外观。主题色 CSS 变量由官方 SDK 自动写入并随主题切换更新。 */
export function setupTelegram(): void {
  const applyScheme = () => {
    document.documentElement.dataset.scheme = tg?.colorScheme ?? 'light'
  }
  applyScheme()
  window.addEventListener('keydown', handleEscape)
  if (!tg) return
  tg.ready()
  tg.expand()
  tg.onEvent('themeChanged', applyScheme)
  if (supports('6.1')) {
    tg.setHeaderColor('secondary_bg_color')
    tg.setBackgroundColor('secondary_bg_color')
    tg.BackButton.onClick(handleBack)
  }
  if (supports('7.10')) tg.setBottomBarColor('secondary_bg_color')
}

/** 读取 `t.me/<bot>?startapp=` 深链参数，兼容各客户端的不同传递方式。 */
export function readStartParam(): string {
  return (
    tg?.initDataUnsafe?.start_param ||
    new URLSearchParams(tg?.initData ?? '').get('start_param') ||
    new URLSearchParams(window.location.search).get('tgWebAppStartParam') ||
    ''
  )
}

export const haptic = {
  success: () => supports('6.1') && tg?.HapticFeedback.notificationOccurred('success'),
  error: () => supports('6.1') && tg?.HapticFeedback.notificationOccurred('error'),
  select: () => supports('6.1') && tg?.HapticFeedback.selectionChanged(),
}

export function setClosingConfirmation(enabled: boolean): void {
  if (!supports('6.2')) return
  if (enabled) tg?.enableClosingConfirmation()
  else tg?.disableClosingConfirmation()
}

export function closeApp(): void {
  tg?.close()
}

/** 打开外部网页；Telegram 自己的链接直接在客户端内跳转。 */
export function openLink(url: string): void {
  if (!tg || !supports('6.1')) window.open(url, '_blank', 'noopener')
  else if (/^https:\/\/t\.me\//i.test(url)) tg.openTelegramLink(url)
  else tg.openLink(url)
}

/**
 * 返回键处理栈：页面在栈底，打开的弹层依次入栈，每次返回只交给栈顶处理。
 * 栈为空时隐藏返回键，由 Telegram 显示原生的关闭按钮。
 */
const backStack: { handler: () => void; overlay: boolean }[] = []

function handleBack(): void {
  backStack[backStack.length - 1]?.handler()
}

/** 桌面端与网页版的 Esc 只关闭弹层，不离开页面。 */
function handleEscape(event: KeyboardEvent): void {
  const top = backStack[backStack.length - 1]
  if (event.key === 'Escape' && top?.overlay) top.handler()
}

function syncBackButton(): void {
  if (!supports('6.1')) return
  if (backStack.length) tg?.BackButton.show()
  else tg?.BackButton.hide()
}

export function pushBackHandler(handler: () => void, { overlay = true } = {}): () => void {
  const entry = { handler, overlay }
  if (overlay) backStack.push(entry)
  else backStack.unshift(entry)
  syncBackButton()
  return () => {
    const index = backStack.indexOf(entry)
    if (index >= 0) backStack.splice(index, 1)
    syncBackButton()
  }
}
