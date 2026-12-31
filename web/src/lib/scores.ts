import type { ScoreReason } from '@/api/types'

const LABELS: Record<ScoreReason, string> = {
  checkin: '签到',
  lucky_checkin: '幸运签到',
  chat: '聊天活跃',
  game: '小游戏奖励',
  admin: '管理员调整',
  warning: '警告扣分',
  register: '注册账号',
  renew: '账号续期',
  generate_code: '生成激活码',
  traffic_pack: '兑换流量包',
  request: '求片',
  rename: '修改用户名',
  red_packet: '抢红包',
  red_packet_send: '发红包',
  lottery: '抽奖奖品',
  blind_box: '开盲盒',
  blind_box_prize: '盲盒内容',
}

const SPENDING = new Set<ScoreReason>([
  'register',
  'renew',
  'generate_code',
  'traffic_pack',
  'request',
  'rename',
  'red_packet_send',
  'blind_box',
])

/** 消费类原因的变动为正，表示操作未完成而退回积分。 */
export const scoreReasonLabel = (reason: ScoreReason, delta: number) =>
  SPENDING.has(reason) && delta > 0 ? `${LABELS[reason]}退回` : LABELS[reason]
