<script setup lang="ts">
import {
  Bell,
  CalendarClock,
  Clapperboard,
  Clock,
  Coins,
  Database,
  Gamepad2,
  Gauge,
  Gift,
  Languages,
  Megaphone,
  MessageSquareOff,
  MessageSquareWarning,
  Package,
  ShieldAlert,
  Siren,
  Subtitles,
  Trophy,
  UserCheck,
  UserCog,
  UserX,
} from '@lucide/vue'
import { computed } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { formatDiscountRate, formatDuration } from '@/lib/format'
import { countLines, describeGroupFilter } from '@/lib/groupFilter'
import { WEEKDAYS } from '@/lib/leaderboards'
import { createResource } from '@/lib/resource'
import { describeSchedule } from '@/lib/schedule'
import { SERVER_TYPE_LABELS } from '@/lib/server'
import { SUBTITLE_FORMATS } from '@/lib/subtitles'
import { settings, useSystem } from '@/stores/settings'

const system = useSystem()
const { servers, routes, securityLock } = settings
const alerts = createResource(() =>
  call('get', '/api/settings/notifications/ops_logs', { query: { limit: 1, offset: 0 } }),
)
void servers.load()
void routes.load()
void securityLock.load()
void alerts.load()

const pointsSummary = computed(() => {
  const s = system.value
  const renew =
    s.points_renew_mode === 'fixed'
      ? `续期 ${s.points_renew_fixed} 积分`
      : `续期 ${s.points_renew_min}–${s.points_renew_max} 积分`
  const discount = s.points_discount_enabled ? `限时${formatDiscountRate(s.points_discount_rate)}` : ''
  return [renew, `签到 ${s.points_checkin_min}–${s.points_checkin_max} 积分`, discount]
    .filter(Boolean)
    .join(' · ')
})
const accountSummary = computed(() => {
  const s = system.value
  const verification = s.enable_verification ? `验证限时 ${s.verification_timeout_minutes} 分钟` : '入群验证已关闭'
  return `${verification} · 过期 ${s.account_delete_grace_days} 天后删号`
})
const watchSummary = computed(() => {
  const cap = system.value.watch_time_daily_cap_seconds
  return cap > 0 ? `每日最多计 ${formatDuration(cap)}` : '每日计时不设上限'
})
const leaderboardSummary = computed(() => {
  const s = system.value
  if (!s.enable_watch_time || !s.enable_watch_time_leaderboard) return '不公开观看时长'
  const weekday = WEEKDAYS[s.schedule_watch_time_leaderboard_weekday]
  return `每${weekday} ${s.schedule_watch_time_leaderboard_time} 公布观看时长`
})
const gamesSummary = computed(() => {
  const status = system.value.chat_drop_games_status
  if (!status) return undefined
  if (status.unavailable_reason && !status.effective_available) return `暂未生效：${status.unavailable_reason}`
  return `${status.playable_games?.length ?? 0} 种玩法可用`
})
const giveawaySummary = computed(() =>
  system.value.giveaways.red_packet_members_can_send ? '成员可以发红包' : '只有管理员能发红包',
)
const blindBoxSummary = computed(() => {
  const { points_mode: mode, price, daily_limit: limit } = system.value.blind_box
  return `每次${mode === 'ratio' ? `续期价格的 ${price}%` : ` ${price} 积分`}，${limit ? `每人每天 ${limit} 次` : '不限次数'}`
})
const mkvSummary = computed(() =>
  system.value.mkvtoolnix_available ? '删除不需要的内封字幕' : '未检测到 mkvtoolnix，无法使用',
)
const subtitleSummary = computed(() => {
  const { subtitle_formats: formats, subtitle_daily_uploads: uploads, subtitle_daily_mb: megabytes } = system.value
  const limits = [uploads && `${uploads} 次`, megabytes && `${megabytes} MB`].filter(Boolean)
  const quota = limits.length ? `每人每天 ${limits.join('、')}` : '不限制上传数量'
  return formats.length < SUBTITLE_FORMATS.length ? `${formats.length} 种格式 · ${quota}` : quota
})
const llmSummary = computed(() =>
  system.value.ai_api_key_masked ? system.value.ai_model : `${system.value.ai_model} · 尚未填写 API Key`,
)
const metadataSummary = computed(() => {
  const state = (configured: string) => (configured ? '已配置' : '未配置')
  return `TMDB ${state(system.value.tmdb_api_key_masked)} · TVDB ${state(system.value.tvdb_api_key_masked)}`
})
const lockSummary = computed(() => {
  const lock = securityLock.data.value
  if (!lock) return securityLock.error.value || undefined
  return lock.locked ? `${lock.locked} / ${lock.total} 个账号已锁定` : `${lock.total} 个账号，未锁定`
})
const routeSummary = computed(() => {
  const list = routes.data.value?.global_routes
  if (!list) return routes.error.value || undefined
  return `${list.filter((route) => route.target_type !== 'disabled').length} / ${list.length} 类全局通知已开启`
})
const alertSummary = computed(() => {
  if (!alerts.data.value) return undefined
  return alerts.data.value.total ? `近 30 天 ${alerts.data.value.total} 条` : '近 30 天没有告警'
})
const opsSummary = computed(() => {
  const days = system.value.db_backup_retention_days
  const schedule = describeSchedule(system.value.schedule_backup_db)
  return `${schedule ? `${schedule} ` : '定时'}备份 · ${days ? `保留 ${days} 天` : '永久保留'}`
})
const usernameSummary = computed(() => {
  const count = countLines(system.value.blocked_usernames) + countLines(system.value.blocked_username_words)
  return count ? `${count} 个` : '未设置'
})
const onOff = (enabled: boolean) => (enabled ? '已开启' : '已关闭')
</script>

<template>
  <AppSection title="媒体服务器">
    <StateView
      v-if="!servers.data.value"
      :loading="servers.loading.value"
      :error="servers.error.value"
      @retry="servers.load"
    />
    <AppCell
      v-for="server in servers.data.value"
      :key="server.id"
      :to="`/settings/servers/${server.id}`"
      :title="server.name"
      :subtitle="`${SERVER_TYPE_LABELS[server.server_type] ?? server.server_type} · ${server.url}`"
    >
      <template #value>
        <StatusBadge :tone="server.is_enabled ? 'ok' : 'neutral'">
          {{ server.is_enabled ? '已启用' : '已停用' }}
        </StatusBadge>
      </template>
    </AppCell>
    <AppCell to="/settings/servers/new" tone="accent" title="添加服务器" />
  </AppSection>

  <AppSection title="账号与安全">
    <AppCell to="/settings/admins" :icon="UserCog" title="Bot 管理员" />
    <AppCell to="/settings/security" :icon="ShieldAlert" title="安全锁定" :subtitle="lockSummary" />
    <AppCell to="/settings/accounts" :icon="UserCheck" title="入群验证与账号期限" :subtitle="accountSummary" />
    <AppCell
      to="/settings/group-filter"
      :icon="MessageSquareOff"
      title="指令与消息名单"
      :subtitle="describeGroupFilter(system)"
    />
    <AppCell to="/settings/usernames" :icon="UserX" title="禁用的用户名" :subtitle="usernameSummary" />
  </AppSection>

  <AppSection title="运营">
    <AppCell to="/settings/announcement" :icon="Megaphone" title="维护公告" />
    <AppCell to="/settings/issues" :icon="MessageSquareWarning" title="片源报错" />
    <AppCell
      to="/settings/points"
      :icon="Coins"
      title="积分与签到"
      :subtitle="system.enable_points ? pointsSummary : undefined"
      :value="onOff(system.enable_points)"
    />
    <AppCell
      to="/settings/watch-time"
      :icon="Clock"
      title="播放时长统计"
      :subtitle="system.enable_watch_time ? watchSummary : undefined"
      :value="onOff(system.enable_watch_time)"
    />
    <AppCell
      to="/settings/leaderboards"
      :icon="Trophy"
      title="榜单"
      :subtitle="leaderboardSummary"
      :value="onOff(system.enable_leaderboards)"
    />
    <AppCell
      to="/settings/traffic"
      :icon="Gauge"
      title="流量采集与配额"
      :subtitle="system.enable_traffic ? `UDP ${system.traffic_udp_host}:${system.traffic_udp_port}` : undefined"
      :value="onOff(system.enable_traffic)"
    />
    <AppCell
      to="/settings/games"
      :icon="Gamepad2"
      title="聊天掉落与小游戏"
      :subtitle="system.enable_chat_drop_games ? gamesSummary : undefined"
      :value="onOff(system.enable_chat_drop_games)"
    />
    <AppCell to="/settings/giveaways" :icon="Gift" title="红包与抽奖" :subtitle="giveawaySummary" />
    <AppCell
      to="/settings/blind-box"
      :icon="Package"
      title="盲盒"
      :subtitle="blindBoxSummary"
      :value="onOff(system.blind_box.enabled)"
    />
  </AppSection>

  <AppSection title="媒体处理">
    <AppCell
      to="/settings/mkv"
      :icon="Clapperboard"
      title="MKV 字幕清理"
      :subtitle="mkvSummary"
      :value="onOff(system.mkvtoolnix_available && system.enable_mkv_process)"
    />
    <AppCell to="/settings/subtitles" :icon="Subtitles" title="上传字幕" :subtitle="subtitleSummary" />
    <AppCell
      to="/settings/llm"
      :icon="Languages"
      title="LLM 元数据翻译"
      :subtitle="system.enable_llm_translate ? llmSummary : undefined"
      :value="onOff(system.enable_llm_translate)"
    />
    <AppCell to="/settings/metadata" :icon="Database" title="元数据 API" :subtitle="metadataSummary" />
  </AppSection>

  <AppSection title="通知与运维">
    <AppCell to="/settings/routes" :icon="Bell" title="通知路由" :subtitle="routeSummary" />
    <AppCell to="/settings/alerts" :icon="Siren" title="运维告警" :subtitle="alertSummary" />
    <AppCell to="/settings/ops" :icon="CalendarClock" title="定时任务与备份" :subtitle="opsSummary" />
  </AppSection>
</template>
