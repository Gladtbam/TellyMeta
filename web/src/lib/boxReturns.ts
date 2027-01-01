import type { BlindBoxConfig, BoxPrize, BoxValues } from '@/api/types'

export interface BoxReturns {
  /** 平均每次返还的积分；倒扣计为负数，其他奖品按兑换价格折合。 */
  average: number
  /** 以下为百分比。 */
  win: number
  even: number
  lose: number
  /** 开出没有兑换价格、无法换算的奖品。 */
  unpriced: number
}

/** 可以按续期价格的比例设置数量的内容。 */
export const isPointsKind = (kind: BoxPrize['kind']) => kind === 'points' || kind === 'penalty'

/** 把续期价格的百分比折算成积分，与后端一致：向下取整，最少为 1。 */
export const percentToPoints = (percent: number | null, renewScore: number) =>
  Math.max(1, Math.floor((renewScore * (percent || 0)) / 100))
export const pointsToPercent = (points: number | null, renewScore: number) =>
  Math.min(MAX_PERCENT, Math.max(1, Math.round(((points || 0) / renewScore) * 100)))
export const MAX_PERCENT = 1000

type PrizeValues = Omit<BoxValues, 'recommended'>
type Terms = Pick<BlindBoxConfig, 'points_mode' | 'price' | 'prizes'>

/** 用 `convert` 换算价格、积分奖品和扣分，其他内容不变。 */
export function convertTerms<T extends Terms>(terms: T, convert: (value: number) => number): T {
  return {
    ...terms,
    price: convert(terms.price),
    prizes: terms.prizes.map((prize) =>
      isPointsKind(prize.kind)
        ? { ...prize, min_amount: convert(prize.min_amount), max_amount: convert(prize.max_amount) }
        : prize,
    ),
  }
}

const round = (value: number) => Math.round(value * 100) / 100

/** 数量每增加 1 相当于多少积分；各服务器价格不同时有多个，没有价格时为空。 */
function unitValues(kind: BoxPrize['kind'], values: PrizeValues): number[] {
  switch (kind) {
    case 'points':
      return [1]
    case 'penalty':
      return [-1]
    case 'empty':
      return [0]
    case 'extend':
      return values.extend
    case 'traffic': // 数量是一份流量包的百分比
      return values.traffic.map((value) => value / 100)
    default:
      return values.code > 0 ? [values.code] : []
  }
}

/** 数量的范围；激活码和空盒没有数量，按 1 计算。 */
function amountRange({ kind, min_amount: min, max_amount: max }: BoxPrize): [number, number] {
  if (kind === 'empty' || kind === 'signup_code' || kind === 'renew_code') return [1, 1]
  return [min || 0, Math.max(min || 0, max || 0)]
}

/** 一种奖品折合的积分范围；没有价格时返回 null。 */
export function estimateWorth(prize: BoxPrize, values: PrizeValues): [number, number] | null {
  const units = unitValues(prize.kind, values)
  if (!units.length) return null
  const [low, high] = amountRange(prize)
  return [round(Math.min(...units) * low), round(Math.max(...units) * high)]
}

/** 估算打开一次盲盒的收益：与价格相比，赚、回本和亏的概率。数量和服务器都按机会均等计算。 */
export function estimateReturns(prizes: BoxPrize[], price: number, values: PrizeValues): BoxReturns {
  const total = prizes.reduce((sum, { weight }) => sum + (weight || 0), 0)
  const result = { average: 0, win: 0, even: 0, lose: 0, unpriced: 0 }
  if (!total) return result
  for (const prize of prizes) {
    const share = (prize.weight || 0) / total
    const units = unitValues(prize.kind, values)
    if (!units.length) result.unpriced += share
    const [low, high] = amountRange(prize)
    const count = high - low + 1
    for (const unit of units) {
      const part = share / units.length
      result.average += (part * unit * (low + high)) / 2
      if (unit <= 0) {
        result[unit === 0 && price === 0 ? 'even' : 'lose'] += part
        continue
      }
      // 数量等于 needed 时刚好回本，更多就是赚
      const needed = price / unit
      const nearest = Math.round(needed)
      const isExact = Math.abs(nearest * unit - price) < 1e-6
      const above = Math.min(count, Math.max(0, high - (isExact ? nearest : Math.floor(needed))))
      const equal = isExact && low <= nearest && nearest <= high ? 1 : 0
      result.win += (part * above) / count
      result.even += (part * equal) / count
      result.lose += (part * (count - above - equal)) / count
    }
  }
  return {
    average: round(result.average),
    win: round(result.win * 100),
    even: round(result.even * 100),
    lose: round(result.lose * 100),
    unpriced: round(result.unpriced * 100),
  }
}
