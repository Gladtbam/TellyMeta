/** 可以用选项设置的执行时间，其余写法直接填写 crontab 表达式。 */
export interface SimpleSchedule {
  repeat: 'day' | 'week' | 'month'
  /** HH:MM */
  time: string
  /** 0 为周日，与 crontab 一致。 */
  weekdays: number[]
  /** 1–31，`L` 为当月最后一天。 */
  day: string
}

/** crontab 的星期，按周一到周日排列。 */
export const CRON_WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日'].map((name, index) => ({
  value: (index + 1) % 7,
  label: `周${name}`,
}))

const SIMPLE = /^(\d{1,2}) (\d{1,2}) (\*|\d{1,2}|L) \* (\*|[0-7](?:,[0-7])*)$/i

export function parseSchedule(expression: string): SimpleSchedule | null {
  const match = SIMPLE.exec(expression)
  if (!match) return null
  const [minute = '', hour = '', day = '', weekday = ''] = match.slice(1)
  if (day !== '*' && weekday !== '*') return null
  return {
    repeat: weekday !== '*' ? 'week' : day !== '*' ? 'month' : 'day',
    time: `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`,
    weekdays: weekday === '*' ? [] : [...new Set(weekday.split(',').map((value) => Number(value) % 7))],
    day: day === '*' ? '1' : day.toUpperCase(),
  }
}

/** 生成 crontab 表达式；时间或星期未选时返回空字符串。 */
export function buildSchedule({ repeat, time, weekdays, day }: SimpleSchedule): string {
  if (!time || (repeat === 'week' && !weekdays.length)) return ''
  const [hour, minute] = time.split(':').map(Number)
  const days = repeat === 'month' ? day : '*'
  const week = repeat === 'week' ? [...weekdays].sort((a, b) => a - b).join(',') : '*'
  return `${minute} ${hour} ${days} * ${week}`
}

/** 将常见的执行时间转换为文字；其余写法返回 `null`。 */
export function describeSchedule(expression: string): string | null {
  const schedule = parseSchedule(expression)
  if (!schedule) return null
  const { repeat, time, weekdays, day } = schedule
  if (repeat === 'day' || weekdays.length === 7) return `每天 ${time}`
  if (repeat === 'month') return `每月${day === 'L' ? '最后一天' : ` ${Number(day)} 日`} ${time}`
  const names = CRON_WEEKDAYS.filter(({ value }) => weekdays.includes(value)).map(({ label }) => label.slice(1))
  return `每周${names.join('、')} ${time}`
}
