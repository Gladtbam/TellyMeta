<script setup lang="ts">
import { Ban, Coins, Gauge, Trash2, TriangleAlert, UserMinus } from '@lucide/vue'
import { computed, ref } from 'vue'
import { call } from '@/api/client'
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
    const result = await call('post', url, { path: path.value })
    void load()
    showResult(result.message, done)
  })

const scoreOpen = ref(false)
const scoreChange = ref<number | null>(null)
function openScore() {
  scoreChange.value = null
  scoreOpen.value = true
}
const submitScore = () =>
  run('score', async () => {
    const change = scoreChange.value
    if (change === null || !Number.isInteger(change)) return showToast('请输入整数')
    const result = await call('post', '/api/miniapp/admin/user/{target_user_id}/change_score', {
      path: path.value,
      body: { score_change: change },
    })
    scoreOpen.value = false
    void load()
    showResult(result.message, '积分已修改')
  })

const trafficOpen = ref(false)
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
    if (!trafficAccount.value) return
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
          <button v-if="account.traffic_limited" type="button" class="text-button account__action" @click="openTraffic(account)">
            <Gauge :size="16" aria-hidden="true" />调整本周期流量
          </button>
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

    <BottomSheet v-model="scoreOpen" title="修改积分">
      <AppSection footer="正数增加积分，负数扣除积分。">
        <NumberField v-model="scoreChange" label="变动积分" placeholder="0" />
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
        <NumberField v-model="trafficDelta" label="增减额度" unit="GiB" step="any" />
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

.account__action {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
}
</style>
