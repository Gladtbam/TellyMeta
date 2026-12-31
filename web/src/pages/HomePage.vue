<script setup lang="ts">
import {
  Bell,
  CircleAlert,
  ClipboardList,
  Gift,
  LayoutDashboard,
  Megaphone,
  MessageSquareWarning,
  Package,
  ReceiptText,
  Settings,
  Trophy,
  UserRound,
  UserSearch,
  WalletCards,
} from '@lucide/vue'
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { ApiError, call } from '@/api/client'
import type { AvailableServer } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import MediaNameSheet from '@/components/MediaNameSheet.vue'
import PriceTag from '@/components/PriceTag.vue'
import ServerLogo from '@/components/ServerLogo.vue'
import SignupSheet from '@/components/SignupSheet.vue'
import StatGrid from '@/components/StatGrid.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { accountExpiry, accountStatus, accountTone, visibleStats } from '@/lib/account'
import { useAction } from '@/lib/action'
import { showCredentialResult } from '@/lib/credentials'
import { showToast } from '@/lib/feedback'
import { formatShortDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'
import { telegramUser } from '@/lib/telegram'
import { activeDiscount, findServerBlock, me, serverBlocks } from '@/stores/me'

const { data: user, error, loading, load } = me
void load()

// 服务状态只是辅助信息，加载较慢或失败时不影响其他内容
const status = createResource(() => call('get', '/api/miniapp/service_status'))
void status.load()
void serverBlocks.load()
const announcement = computed(() => status.data.value?.announcement)
const offlineServers = computed(
  () => new Set(status.data.value?.servers.filter((server) => !server.is_online).map(({ id }) => id)),
)

const displayName = [telegramUser?.first_name, telegramUser?.last_name].filter(Boolean).join(' ')
const avatarFailed = ref(false)

const unread = computed(() => user.value?.unread_notification_count ?? 0)
const visible = computed(() => (user.value ? visibleStats(user.value) : null))
const stats = computed(() => {
  const data = user.value
  if (!data || !visible.value) return []
  return [
    visible.value.points && { label: '当前积分', value: data.score },
    visible.value.checkin && { label: '连续签到', value: data.consecutive_checkin_count, unit: '天' },
    visible.value.checkin && { label: '累计签到', value: data.checkin_count, unit: '天' },
    { label: '警告', value: data.warning_count, unit: '次' },
  ].filter((item) => item !== false) as { label: string; value: number; unit?: string }[]
})

const renewDiscount = computed(() => (activeDiscount.value?.apply_renew ? activeDiscount.value : null))
const canRequest = computed(() => user.value?.media_accounts.some((account) => account.allow_request))

const signupDiscount = computed(() =>
  activeDiscount.value?.apply_register ? activeDiscount.value.label : undefined,
)

function signupTone(server: AvailableServer) {
  if (!server.can_register) return 'neutral'
  return server.registration_mode === 'default' ? 'info' : 'ok'
}

const selectedServer = ref<AvailableServer | null>(null)
const signupOpen = ref(false)
function openSignup(server: AvailableServer) {
  selectedServer.value = server
  signupOpen.value = true
}

const code = ref('')
const nameOpen = ref(false)
const nameMessage = ref('')
const { busy, run } = useAction()
/** 注册码需要用户名：第一次提交只用来识别类型，填写用户名后再次提交才会使用。 */
function redeem(mediaName?: string) {
  const value = code.value.trim()
  if (!value) return showToast('请先输入兑换码')
  void run('redeem', async () => {
    const result = await call('post', '/api/miniapp/redeem_code', {
      body: { code: value, media_name: mediaName ?? '' },
      idempotent: true,
      allowFailure: true,
    })
    if (result.needs_media_name) {
      nameMessage.value = result.message ?? ''
      nameOpen.value = true
      return
    }
    if (!result.success) throw new ApiError(result.message || '兑换失败', 200)
    nameOpen.value = false
    code.value = ''
    void load()
    showCredentialResult(result, '兑换成功')
  })
}
</script>

<template>
  <main class="page">
    <header class="profile">
      <img
        v-if="telegramUser?.photo_url && !avatarFailed"
        class="profile__avatar"
        :src="telegramUser.photo_url"
        alt=""
        @error="avatarFailed = true"
      />
      <span v-else class="profile__avatar"><UserRound :size="26" aria-hidden="true" /></span>
      <div class="profile__text">
        <h1 class="profile__name">{{ displayName || '个人中心' }}</h1>
        <p v-if="telegramUser" class="profile__id">ID {{ telegramUser.id }}</p>
      </div>
      <RouterLink
        to="/notifications"
        class="profile__action"
        :aria-label="unread ? `通知中心，${unread} 条未读` : '通知中心'"
      >
        <Bell :size="22" aria-hidden="true" />
        <span v-if="unread" class="profile__badge" aria-hidden="true">{{ unread > 99 ? '99+' : unread }}</span>
      </RouterLink>
      <RouterLink v-if="user?.is_admin" to="/settings" class="profile__action" aria-label="系统设置">
        <Settings :size="22" aria-hidden="true" />
      </RouterLink>
    </header>

    <AppSection v-if="announcement">
      <div class="notice notice--info">
        <Megaphone :size="20" aria-hidden="true" />
        <div>
          <p class="prewrap">{{ announcement.text }}</p>
          <p class="announcement__time">
            {{
              announcement.ends_at
                ? `预计 ${formatShortDateTime(announcement.ends_at)} 结束`
                : `${formatShortDateTime(announcement.published_at)} 发布`
            }}
          </p>
        </div>
      </div>
    </AppSection>

    <StateView v-if="!user" :loading="loading" :error="error" @retry="load" />
    <template v-else>
      <AppSection v-if="unread">
        <AppCell
          to="/notifications"
          :icon="CircleAlert"
          :tone="user.has_unread_mandatory_notification ? 'danger' : undefined"
          :title="`${unread} 条通知未能私聊送达`"
          :subtitle="
            user.has_unread_mandatory_notification
              ? '其中包含重要通知，请尽快查看。'
              : '请在通知中心查看，并确认没有停用机器人私聊。'
          "
        />
      </AppSection>

      <AppSection>
        <StatGrid :stats="stats" />
        <AppCell v-if="visible?.renewCost" title="续期与注册所需">
          <template v-if="renewDiscount?.end_at" #subtitle>
            限时优惠至 {{ formatShortDateTime(renewDiscount.end_at) }}
          </template>
          <template #value>
            <PriceTag
              :cost="user.renew_score"
              :base="renewDiscount ? user.base_renew_score : undefined"
              :label="renewDiscount?.label"
            />
          </template>
        </AppCell>
        <AppCell v-if="visible?.points" to="/scores" :icon="ReceiptText" title="积分明细" />
        <AppCell v-if="user.leaderboards?.length" to="/leaderboards" :icon="Trophy" title="榜单" />
        <AppCell v-if="user.show_red_packets" to="/red-packets" :icon="WalletCards" title="红包" />
        <AppCell v-if="user.show_lotteries" to="/lotteries" :icon="Gift" title="抽奖" />
        <AppCell v-if="user.show_blind_boxes" to="/blind-boxes" :icon="Package" title="盲盒" />
        <AppCell v-if="user.is_admin" to="/overview" :icon="LayoutDashboard" title="运营概览" />
        <AppCell v-if="user.is_admin" to="/users" :icon="UserSearch" title="查找用户" />
      </AppSection>

      <AppSection
        v-if="user.media_accounts.length"
        title="我的媒体账号"
        :footer="offlineServers.size ? '离线的服务器暂时无法播放，请等待恢复。' : undefined"
      >
        <AppCell
          v-for="account in user.media_accounts"
          :key="account.server_id"
          :to="`/account/${account.server_id}`"
          :title="account.server_name"
        >
          <template #icon><ServerLogo :type="account.server_type" /></template>
          <template #subtitle>
            <strong>{{ account.server_type }}</strong> · {{ account.media_name }}<br />
            {{ account.is_admin_bound ? '' : '到期 ' }}{{ accountExpiry(account) }}
          </template>
          <template #value>
            <StatusBadge v-if="offlineServers.has(account.server_id)" tone="danger">服务器离线</StatusBadge>
            <StatusBadge v-else :tone="accountTone(account, findServerBlock(account.server_id))">
              {{ accountStatus(account, findServerBlock(account.server_id)) }}
            </StatusBadge>
          </template>
        </AppCell>
        <AppCell v-if="canRequest" to="/requests" tone="accent" :icon="ClipboardList" title="我的求片" />
        <AppCell to="/issues" tone="accent" :icon="MessageSquareWarning" title="片源报错" />
      </AppSection>

      <AppSection v-if="user.available_servers.length" title="可注册的媒体服务">
        <AppCell
          v-for="server in user.available_servers"
          :key="server.server_id"
          action
          :title="server.server_name"
          @click="openSignup(server)"
        >
          <template #icon><ServerLogo :type="server.server_type" /></template>
          <template #subtitle>
            <strong>{{ server.server_type }}</strong>
            <template v-if="!server.can_register && server.reason"> · {{ server.reason }}</template>
          </template>
          <template #value>
            <PriceTag
              v-if="server.requires_points && signupDiscount && server.base_points_cost > server.points_cost"
              :cost="server.points_cost"
              :base="server.base_points_cost"
              :label="signupDiscount"
            />
            <StatusBadge v-else :tone="signupTone(server)">{{ server.status_label }}</StatusBadge>
          </template>
        </AppCell>
      </AppSection>

      <AppSection v-if="!user.media_accounts.length && !user.available_servers.length" title="媒体服务">
        <StateView empty="暂无可用的媒体服务器" />
      </AppSection>

      <AppSection title="兑换码" footer="注册码用于开通账号，续期码用于延长有效期。">
        <form class="redeem" @submit.prevent="redeem()">
          <label class="sr-only" for="redeem-code">注册码或续期码</label>
          <input
            id="redeem-code"
            v-model="code"
            class="input"
            placeholder="输入注册码或续期码"
            autocomplete="off"
            autocapitalize="off"
            spellcheck="false"
            enterkeyhint="done"
          />
          <button type="submit" class="button" :disabled="busy !== null">{{ busy ? '兑换中…' : '兑换' }}</button>
        </form>
      </AppSection>

      <SignupSheet v-model="signupOpen" :server="selectedServer" :user="user" />
      <MediaNameSheet
        v-model="nameOpen"
        title="开通账号"
        :message="nameMessage"
        submit-label="开通账号"
        busy-label="正在开通…"
        :busy="busy !== null"
        @submit="redeem"
      />
    </template>
  </main>
</template>

<style scoped>
.profile {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 4px 0 8px;
}

.profile__avatar {
  display: grid;
  flex: none;
  place-items: center;
  width: 52px;
  height: 52px;
  border-radius: 50%;
  object-fit: cover;
  background: var(--fill);
  color: var(--muted);
}

.profile__text {
  flex: 1;
  min-width: 0;
}

.profile__name {
  overflow: hidden;
  font-size: 1.25rem;
  font-weight: 700;
  line-height: 1.25;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.profile__id {
  color: var(--muted);
  font-size: 0.875rem;
  font-variant-numeric: tabular-nums;
}

.profile__action {
  position: relative;
  display: grid;
  flex: none;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 50%;
}

.profile__action:active {
  background: var(--fill);
}

.profile__badge {
  position: absolute;
  top: 2px;
  right: 0;
  min-width: 19px;
  padding: 0 5px;
  border: 2px solid var(--bg);
  border-radius: 999px;
  background: var(--danger);
  color: #fff;
  font-size: 0.6875rem;
  font-weight: 600;
  line-height: 16px;
  text-align: center;
}

.announcement__time {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.profile ~ .section {
  margin-top: var(--gap-section);
}

.redeem {
  display: flex;
  gap: 8px;
  padding: 12px;
}

.redeem .button {
  flex: none;
  min-height: 44px;
}
</style>
