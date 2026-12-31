export function formatDuration(seconds: number | null | undefined): string {
  const total = Math.max(0, Math.floor(Number(seconds) || 0))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  if (hours > 0) return minutes > 0 ? `${hours} 小时 ${minutes} 分钟` : `${hours} 小时`
  if (minutes > 0) return `${minutes} 分钟`
  return `${total % 60} 秒`
}

const BYTE_UNITS = ['B', 'KiB', 'MiB', 'GiB', 'TiB']

export function formatBytes(bytes: number | null | undefined): string {
  let size = Math.max(0, Number(bytes) || 0)
  let unit = 0
  while (size >= 1024 && unit < BYTE_UNITS.length - 1) {
    size /= 1024
    unit += 1
  }
  return `${size.toFixed(2)} ${BYTE_UNITS[unit]}`
}

export function formatPercent(percent: number): string {
  const value = Math.max(0, Math.min(100, percent || 0))
  return Number.isInteger(value) ? `${value}%` : `${value.toFixed(1)}%`
}

const pad = (value: number) => String(value).padStart(2, '0')

function parseDate(iso: string | null | undefined): Date | null {
  if (!iso) return null
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? null : date
}

export function formatDate(iso: string | null | undefined): string {
  const date = parseDate(iso)
  if (!date) return '未知'
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

export function formatDateTime(iso: string | null | undefined): string {
  const date = parseDate(iso)
  if (!date) return iso ?? ''
  return `${formatDate(iso)} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function formatShortDateTime(iso: string | null | undefined): string {
  const date = parseDate(iso)
  if (!date) return ''
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/** mm:ss 计时器文本。 */
export function formatClock(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds))
  return `${pad(Math.floor(total / 60))}:${pad(total % 60)}`
}

/** 将折扣系数转换为中文折数，例如 0.85 → 8.5折。 */
export function formatDiscountRate(rate: number | null | undefined): string {
  if (!rate || !Number.isFinite(rate) || rate <= 0 || rate >= 1) return '--'
  return `${Math.round(rate * 1000) / 100}折`
}

/** Unix 秒与 `<input type="datetime-local">` 本地时间互转；0 或空值表示未设置。 */
export function timestampToLocalInput(raw: string | number | null | undefined): string {
  const seconds = Number.parseInt(String(raw ?? ''), 10)
  if (!Number.isFinite(seconds) || seconds <= 0) return ''
  const date = new Date(seconds * 1000)
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function localInputToTimestamp(value: string): string {
  const ms = value ? new Date(value).getTime() : Number.NaN
  return Number.isFinite(ms) && ms > 0 ? String(Math.floor(ms / 1000)) : '0'
}

/** 当前时间之后若干小时的整点，作为 `<input type="datetime-local">` 的默认值。 */
export function hoursLaterInput(hours: number): string {
  const seconds = Math.floor(Date.now() / 3_600_000 + hours) * 3600
  return timestampToLocalInput(seconds)
}

const splitIds = (raw: string) => raw.split(/[,，、;；\s]+/).filter(Boolean)

/** 解析以逗号、空白或换行分隔的正整数列表；先用 `checkIdList` 确认格式。 */
export const parseIdList = (raw: string): number[] => splitIds(raw).map(Number)

/** 指出列表中不是正整数的内容，空字符串表示全部有效。 */
export function checkIdList(raw: string): string {
  const invalid = splitIds(raw).find((part) => !/^[1-9]\d*$/.test(part))
  return invalid ? `「${invalid}」不是有效的 ID，只能填写正整数` : ''
}
