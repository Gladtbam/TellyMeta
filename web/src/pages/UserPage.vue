<script setup lang="ts">
import {
  Ban,
  CircleCheck,
  CircleOff,
  Coins,
  Gauge,
  LockOpen,
  Trash2,
  TriangleAlert,
  UserMinus,
} from '@lucide/vue'
import { computed, ref } from 'vue'
import { call, type Schemas } from '@/api/client'
import type { MediaAccount } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import NumberField from '@/components/NumberField.vue'
import QuickValues from '@/components/QuickValues.vue'
import ServerLogo from '@/components/ServerLogo.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import {
  accountExpiry,
  accountStatus,
  accountTone,
  hasTraffic,
  showsAutoRenew,
  trafficNote,
  trafficRemaining,
  visibleStats,
  watchPercent,
} from '@/lib/account'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult, showToast } from '@/lib/feedback'
import { findInvalidControl } from '@/lib/form'
import { formatBytes, formatDate, formatDuration, formatPercent } from '@/lib/format'
import { createResource } from '@/lib/resource'

const props = defineProps<{ userId: number }>()
const path = computed(() => ({ target_user_id: props.userId }))

const { data: user, error, loading, load } = createResource(() =>
  call('get', '/api/miniapp/admin/user/{target_user_id}', { path: path.value }),
)
void load()

const name = computed(() => {
  if (!user.value) return ''
  return user.value.full_name || (user.value.username ? `@${user.value.username}` : `用户 ${user.value.id}`)
})
const visible = computed(() => (user.value ? visibleStats(user.value) : null))

function trafficLine(account: MediaAccount): string {
  const quota = account.traffic_quota_bytes > 0 ? formatBytes(account.traffic_quota_bytes) : '不限'
  const remaining = trafficRemaining(account)
  return [
    `流量 ${formatBytes(account.cycle_traffic_bytes)} / ${quota}`,
    remaining !== null && `基础剩余 ${formatBytes(remaining)}`,
    account.traffic_pack_bytes > 0 && `流量包 ${formatBytes(account.traffic_pack_bytes)}`,
    trafficNote(account),
    `${formatDate(account.next_reset_at)} 重置`,
  ]
    .filter(Boolean)
    .join(' · ')
}

function accountLines(account: MediaAccount): string[] {
  const lines = [`${account.media_name} · 到期 ${accountExpiry(account)}`]
  if (account.enable_watch_time) {
    lines.push(
      `观看 本周期 ${formatDuration(account.cycle_watch_time_seconds)} · 累计 ${formatDuration(account.total_watch_time_seconds)}`,
    )
  }
  if (account.watch_time_renewal_open) lines.push(`观看度 ${formatPercent(watchPercent(account))}`)
  if (account.watch_time_renewal_open || showsAutoRenew(account)) {
    lines.push(`自动续期${account.auto_renew ? '已开启' : '未开启'}`)
  }
  if (hasTraffic(account)) lines.push(trafficLine(account))
  return lines
}

const { busy, run } = useAction()

const ACTIONS = {
  warn: {
    url: '/api/miniapp/admin/user/{target_user_id}/warn',
    title: '警告此用户？',
    message: '警告次数会增加 1 次，并按规则处理。',
    confirmText: '发出警告',
    done: '已警告该用户',
  },
  kick: {
    url: '/api/miniapp/admin/user/{target_user_id}/kick',
    title: '踢出群组？',
    message: '该用户会被移出群组，其媒体账号也会一并清理。',
    confirmText: '踢出并清理',
    done: '已踢出用户',
  },
  ban: {
    url: '/api/miniapp/admin/user/{target_user_id}/ban',
    title: '封禁此用户？',
    message: '该用户会在群组中被封禁，无法继续发言。',
    confirmText: '封禁用户',
    done: '已封禁用户',
  },
  del: {
    url: '/api/miniapp/admin/user/{target_user_id}/del',
    title: '删除全部媒体账号？',
    message: '该用户在所有服务器上的媒体账号都会被删除，无法恢复。',
    confirmText: '永久删除',
    done: '媒体账号已删除',
  },
} as const

const perform = (key: keyof typeof ACTIONS) =>
  run(key, async () => {
    const { url, done, ...dialog } = ACTIONS[key]
    if (!(await confirmDialog({ ...dialog, danger: true }))) return
    // 操作可能只完成了一部分，失败时也要重新读取
    const result = await call('post', url, { path: path.value }).finally(() => void load())
    showResult(result.message, done)
  })

type StatusAction = 'suspend' | 'restore' | 'unlock'

/** 账号当前可执行的操作；安全锁定只能由用户重置密码解除，超流停用通过调整流量解除。 */
function statusActions(account: MediaAccount): StatusAction[] {
  if (account.is_admin_bound) return account.server_block ? ['unlock'] : []
  if (account.is_admin_suspended) return ['restore']
  if (account.is_banned) return ['restore', 'suspend']
  return account.server_block ? ['unlock', 'suspend'] : ['suspend']
}

const STATUS_ACTIONS = {
  suspend: { icon: CircleOff, label: () => '停用账号' },
  restore: {
    icon: CircleCheck,
    label: (account: MediaAccount) => (account.is_admin_suspended ? '恢复账号' : '解封账号'),
  },
  unlock: {
    icon: LockOpen,
    label: (account: MediaAccount) => (account.server_block === 'disabled' ? '解除停用' : '解除锁定'),
  },
} as const

const statusOpen = ref(false)
const statusAction = ref<'suspend' | 'restore'>('suspend')
const statusAccount = ref<MediaAccount | null>(null)
const statusReason = ref('')
const extendDays = ref<number | null>(null)

const statusFooter = computed(() => {
  const account = statusAccount.value
  if (!account) return ''
  if (statusAction.value === 'suspend') {
    return '停用后用户无法登录和播放，续期、重置密码都不会恢复，只能由管理员恢复。有效期照常计算，到期后仍会按规则删号。用户会收到通知。'
  }
  const parts = [
    account.is_banned &&
      (account.is_admin_suspended
        ? '账号同时已过期。填写天数会一并延长有效期，留空则只解除管理员停用。'
        : '账号已过期，从现在起延长有效期即可解封。'),
    account.is_security_locked && '账号仍处于安全锁定，用户重置密码后才能使用。',
    account.is_traffic_suspended && '账号仍处于超流停用，需要再调整流量。',
    '用户会收到通知。',
  ]
  return parts.filter(Boolean).join('')
})

function openStatus(account: MediaAccount, action: StatusAction) {
  if (action === 'unlock') return void changeStatus(account, { action, reason: '' })
  statusAccount.value = account
  statusAction.value = action
  statusReason.value = ''
  extendDays.value = account.is_banned && !account.is_admin_suspended ? 30 : null
  statusOpen.value = true
}

const changeStatus = (account: MediaAccount, body: Schemas['AdminAccountStatusDto']) =>
  run('status', async () => {
    const result = await call(
      'post',
      '/api/miniapp/admin/user/{target_user_id}/accounts/{server_id}/status',
      { path: { ...path.value, server_id: account.server_id }, body },
    )
    statusOpen.value = false
    void load()
    showResult(result.message, '账号状态已更新')
  })

function submitStatus() {
  const account = statusAccount.value
  if (!account) return
  const isRestore = statusAction.value === 'restore'
  if (isRestore && !account.is_admin_suspended && !extendDays.value) return showToast('请填写要延长的天数')
  void changeStatus(account, {
    action: statusAction.value,
    reason: statusReason.value.trim(),
    extend_days: isRestore && account.is_banned ? extendDays.value : null,
  })
}

const scoreOpen = ref(false)
const scoreFields = ref<HTMLElement | null>(null)
const scoreChange = ref<number | null>(null)
function openScore() {
  scoreChange.value = null
  scoreOpen.value = true
}
const submitScore = () =>
  run('score', async () => {
    const change = scoreChange.value
    const invalid = scoreFields.value && findInvalidControl(scoreFields.value)
    if (invalid || change === null) return invalid?.focus()
    const result = await call('post', '/api/miniapp/admin/user/{target_user_id}/change_score', {
      path: path.value,
      body: { score_change: change },
    })
    scoreOpen.value = false
    void load()
    showResult(result.message, '积分已修改')
  })

const trafficOpen = ref(false)
const trafficFields = ref<HTMLElement | null>(null)
const trafficAccount = ref<MediaAccount | null>(null)
const trafficDelta = ref<number | null>(0)
const resetUsage = ref(false)
function openTraffic(account: MediaAccount) {
  trafficAccount.value = account
  trafficDelta.value = 0
  resetUsage.value = false
  trafficOpen.value = true
}
const submitTraffic = () =>
  run('traffic', async () => {
    const delta = trafficDelta.value ?? 0
    const invalid = trafficFields.value && findInvalidControl(trafficFields.value)
    if (invalid || !trafficAccount.value) return invalid?.focus()
    if (delta === 0 && !resetUsage.value) return showToast('请填写调额，或选择清零已用流量')
    const result = await call(
      'post',
      '/api/miniapp/admin/user/{target_user_id}/accounts/{server_id}/traffic_adjust',
      {
        path: { ...path.value, server_id: trafficAccount.value.server_id },
        body: { delta_gib: delta, reset_cycle_usage: resetUsage.value },
      },
    )
    trafficOpen.value = false
    void load()
    showResult(result.message, '流量已调整')
  })
</script>

<template>
  <main class="page">
    <StateView v-if="!user" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <header class="head">
        <h1 class="page__title">{{ name }}</h1>
        <p class="head__meta">
          <span>ID {{ user.id }}</span>
          <span v-if="user.username && user.full_name">@{{ user.username }}</span>
          <StatusBadge v-if="user.is_admin" tone="info">管理员</StatusBadge>
          <StatusBadge :tone="user.is_group_member ? 'ok' : 'neutral'">
            {{ user.is_group_member ? '群成员' : '未加群' }}
          </StatusBadge>
        </p>
      </header>

      <AppSection title="用户数据">
        <template v-if="visible">
          <AppCell v-if="visible.points" :to="`/user/${userId}/scores`" title="当前积分" :value="user.score" />
          <template v-if="visible.checkin">
            <AppCell title="连续签到" :value="`${user.consecutive_checkin_count} 天`" />
            <AppCell title="累计签到" :value="`${user.checkin_count} 天`" />
          </template>
          <AppCell title="警告次数" :value="`${user.warning_count} 次`" />
          <AppCell v-if="visible.renewCost" title="续期与注册所需" :value="`${user.renew_score} 积分`" />
          <template v-if="visible.watchTime">
            <AppCell title="本周期观看" :value="formatDuration(user.cycle_watch_time_seconds)" />
            <AppCell title="累计观看" :value="formatDuration(user.total_watch_time_seconds)" />
          </template>
        </template>
      </AppSection>

      <AppSection title="媒体账号">
        <StateView v-if="!user.media_accounts.length" empty="没有绑定媒体账号" />
        <div v-for="account in user.media_accounts" :key="account.server_id" class="account">
          <div class="account__head">
            <h3 class="account__name">
              <ServerLogo :type="account.server_type" :size="22" />
              {{ account.server_name }} <small>{{ account.server_type }}</small>
            </h3>
            <StatusBadge :tone="accountTone(account)">{{ accountStatus(account) }}</StatusBadge>
          </div>
          <p v-for="line in accountLines(account)" :key="line" class="account__line">{{ line }}</p>
          <p v-if="account.server_block === 'login_locked'" class="account__line">
            多次输错密码，已被媒体服务器锁定。用户可以自行重置密码解除。
          </p>
          <p v-else-if="account.server_block" class="account__line">
            账号在媒体服务器后台被停用，用户重置密码不会恢复。
          </p>
          <div class="account__actions">
            <button
              v-for="action in statusActions(account)"
              :key="action"
              type="button"
              class="text-button account__action"
              :disabled="busy !== null"
              @click="openStatus(account, action)"
            >
              <component :is="STATUS_ACTIONS[action].icon" :size="16" aria-hidden="true" />
              {{ STATUS_ACTIONS[action].label(account) }}
            </button>
            <button v-if="account.traffic_limited" type="button" class="text-button account__action" @click="openTraffic(account)">
              <Gauge :size="16" aria-hidden="true" />调整本周期流量
            </button>
          </div>
        </div>
      </AppSection>

      <AppSection title="管理操作">
        <AppCell v-if="visible?.points" action :icon="Coins" title="修改积分" @click="openScore" />
        <AppCell action :icon="TriangleAlert" title="警告" :busy="busy === 'warn'" @click="perform('warn')" />
        <AppCell action tone="danger" :icon="UserMinus" title="踢出群组" :busy="busy === 'kick'" @click="perform('kick')" />
        <AppCell action tone="danger" :icon="Ban" title="封禁用户" :busy="busy === 'ban'" @click="perform('ban')" />
        <AppCell action tone="danger" :icon="Trash2" title="删除全部媒体账号" :busy="busy === 'del'" @click="perform('del')" />
      </AppSection>
    </template>

    <BottomSheet
      v-model="statusOpen"
      :title="statusAccount ? STATUS_ACTIONS[statusAction].label(statusAccount) : ''"
    >
      <AppSection
        :title="statusAccount ? `${statusAccount.media_name} · ${statusAccount.server_name}` : undefined"
        :footer="statusFooter"
      >
        <template v-if="statusAction === 'restore' && statusAccount?.is_banned">
          <NumberField
            v-model="extendDays"
            label="延长天数"
            unit="天"
            :min="1"
            :max="3650"
            :optional="statusAccount.is_admin_suspended"
          />
          <QuickValues v-model="extendDays" :values="[7, 30, 90, 365]" unit="天" />
        </template>
        <TextField v-model="statusReason" label="说明（可选）" placeholder="会一并发给用户" />
      </AppSection>
      <template #footer>
        <button
          type="button"
          class="button"
          :class="{ 'button--danger': statusAction === 'suspend' }"
          :disabled="busy !== null"
          @click="submitStatus"
        >
          {{ statusAccount ? `确认${STATUS_ACTIONS[statusAction].label(statusAccount).slice(0, 2)}` : '' }}
        </button>
      </template>
    </BottomSheet>

    <BottomSheet v-model="scoreOpen" title="修改积分">
      <AppSection footer="正数增加积分，负数扣除积分。">
        <div ref="scoreFields"><NumberField v-model="scoreChange" label="变动积分" placeholder="0" /></div>
        <QuickValues v-model="scoreChange" :values="[10, 50, 100, -10, -50]" />
      </AppSection>
      <template #footer>
        <button type="button" class="button" :disabled="busy !== null" @click="submitScore">确认修改</button>
      </template>
    </BottomSheet>

    <BottomSheet v-model="trafficOpen" title="调整本周期流量">
      <AppSection
        :title="trafficAccount?.server_name"
        footer="只影响本周期，重置后失效。若流量恢复到配额内，超流停用会自动解除。"
      >
        <div ref="trafficFields">
          <NumberField v-model="trafficDelta" label="增减额度" unit="GiB" step="any" />
        </div>
        <QuickValues v-model="trafficDelta" :values="[5, 10, 50, -5, 0]" unit="GiB" />
        <SwitchCell v-model="resetUsage" title="同时清零本周期已用流量" />
      </AppSection>
      <template #footer>
        <button type="button" class="button" :disabled="busy !== null" @click="submitTraffic">确认调整</button>
      </template>
    </BottomSheet>
  </main>
</template>

<style scoped>
.head__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  padding: 0 var(--cell-x);
  color: var(--muted);
  font-size: 0.875rem;
}

.head ~ .section {
  margin-top: var(--gap-section);
}

.account {
  padding: 12px var(--cell-x);
}

.account__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.account__name {
  font-weight: 600;
}

.account__name small {
  color: var(--muted);
  font-weight: 400;
}

.account__line {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.account__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 20px;
  margin-top: 6px;
}

.account__action {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
</style>
