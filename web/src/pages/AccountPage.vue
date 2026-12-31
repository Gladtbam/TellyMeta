<script setup lang="ts">
import {
  Ban,
  CalendarSync,
  EyeOff,
  Film,
  KeyRound,
  Lock,
  MessageSquareWarning,
  MonitorSmartphone,
  Package,
  ShieldAlert,
  Subtitles,
  Ticket,
  Trash2,
  UserPen,
} from '@lucide/vue'
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import CopyCell from '@/components/CopyCell.vue'
import MediaNameSheet from '@/components/MediaNameSheet.vue'
import MeterCell from '@/components/MeterCell.vue'
import PriceTag from '@/components/PriceTag.vue'
import ServerTypeCell from '@/components/ServerTypeCell.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import {
  accountExpiry,
  accountStatus,
  accountTone,
  autoRenewHint,
  hasTraffic,
  isRestricted,
  showsAutoRenew,
  trafficNote,
  trafficPercent,
  trafficRemaining,
  watchPercent,
  watchStatusText,
} from '@/lib/account'
import { useAction } from '@/lib/action'
import { showCredentialResult } from '@/lib/credentials'
import { chooseDialog, confirmDialog, showResult } from '@/lib/feedback'
import { formatBytes, formatDate, formatDuration, formatPercent } from '@/lib/format'
import { closeApp } from '@/lib/telegram'
import { activeDiscount, findAccount, findServerBlock, me, refreshPrices, serverBlocks } from '@/stores/me'

const props = defineProps<{ serverId: number }>()
const router = useRouter()
const path = computed(() => ({ server_id: props.serverId }))

const { data: user, error, loading, load } = me
void load()
const account = computed(() => findAccount(props.serverId))

void serverBlocks.load()
/** 另有停用原因时，重置密码不能恢复登录，只提示该原因。 */
const serverBlock = computed(() =>
  account.value && !isRestricted(account.value) ? findServerBlock(props.serverId) : null,
)

const percent = computed(() => (account.value ? trafficPercent(account.value) : null))
const trafficTone = computed(() => {
  if (account.value?.is_traffic_suspended) return 'danger'
  return (percent.value ?? 0) >= 80 ? 'warn' : undefined
})
const quotaNote = computed(() => {
  if (!account.value) return ''
  const remaining = trafficRemaining(account.value)
  return [remaining !== null && `基础剩余 ${formatBytes(remaining)}`, trafficNote(account.value)]
    .filter(Boolean)
    .join(' · ')
})
const canRenew = computed(
  () => account.value?.watch_time_renewal_eligible || account.value?.can_points_renew,
)
const discountLabel = computed(() => activeDiscount.value?.label)

/** 仅当折扣适用于该项目时返回原价，用于展示划线价。 */
const renewBase = computed(() =>
  activeDiscount.value?.apply_renew ? user.value?.base_renew_score : undefined,
)

function costText(cost: number, base: number | undefined): string {
  return base !== undefined && base > cost
    ? `限时${discountLabel.value}，将消耗 ${cost} 积分（原价 ${base}）`
    : `将消耗 ${cost} 积分`
}

const { busy, run } = useAction()

async function setAutoRenew(enabled: boolean) {
  const result = await call('post', '/api/miniapp/accounts/{server_id}/toggle_auto_renew', {
    path: path.value,
    body: { enabled },
  })
  if (account.value) account.value.auto_renew = result.new_state ?? enabled
  showResult(result.message, enabled ? '已开启自动续期' : '已关闭自动续期')
}

const renew = () =>
  run('renew', async () => {
    await refreshPrices()
    const current = account.value
    if (!current || !user.value) return
    const free = current.watch_time_renewal_eligible
    const confirmed = await confirmDialog({
      title: '续期账号',
      message: free
        ? '本周期观看度已达 100%，本次续期免费。'
        : `${costText(user.value.renew_score, renewBase.value)}。`,
      confirmText: free ? '免费续期' : '确认续期',
    })
    if (!confirmed) return
    const result = await call('post', '/api/miniapp/accounts/{server_id}/renew', {
      path: path.value,
      idempotent: true,
    })
    void load()
    showResult(result.message, '续期成功')
  })

function unsuspendHint(): string {
  if (!account.value?.is_traffic_suspended) return ''
  if (account.value.is_admin_suspended) {
    return '\n兑换后会解除超流停用，但账号已被管理员停用，需要联系管理员恢复。'
  }
  if (account.value.is_security_locked) {
    return '\n兑换后会解除超流停用，但账号仍处于安全锁定，需要重置密码才能播放。'
  }
  if (account.value.is_banned) {
    return '\n兑换后会解除超流停用，但账号已过期封禁，需要续期才能播放。'
  }
  return '\n兑换后会立即解除超流停用并恢复播放。'
}

const buyTraffic = () =>
  run('traffic', async () => {
    await refreshPrices()
    const current = account.value
    if (!current) return
    const resetDate = current.next_reset_at ? formatDate(current.next_reset_at) : '下次重置日'
    const confirmed = await confirmDialog({
      title: `兑换 ${current.traffic_pack_size_gib} GiB 流量包`,
      message: `${costText(current.traffic_pack_cost_score, activeDiscount.value ? current.base_traffic_pack_cost_score : undefined)}。流量包仅当期有效，${resetDate} 重置时清零。${unsuspendHint()}`,
      confirmText: '确认兑换',
    })
    if (!confirmed) return
    const result = await call('post', '/api/miniapp/accounts/{server_id}/redeem_traffic_pack', {
      path: path.value,
      body: { quantity: 1 },
      idempotent: true,
    })
    void load()
    showResult(result.message, '流量包兑换成功')
  })

const toggleNsfw = () =>
  run('nsfw', async () => {
    const confirmed = await confirmDialog({
      title: '切换 NSFW 权限',
      message: '已开启则关闭，已关闭则开启。切换后媒体库的可见范围会随之变化。',
      confirmText: '切换',
    })
    if (!confirmed) return
    const result = await call('post', '/api/miniapp/accounts/{server_id}/toggle_nsfw', {
      path: path.value,
      idempotent: true,
    })
    showResult(result.message, '已切换')
  })

const renameOpen = ref(false)
const openRename = () =>
  run('open-rename', async () => {
    await refreshPrices()
    renameOpen.value = true
  })
const canAffordRename = computed(
  () => (user.value?.score ?? 0) >= (account.value?.rename_points_cost ?? 0),
)
const renameMessage = computed(() => {
  const current = account.value
  if (!current) return ''
  const notes = [`只修改 ${current.server_type} 的登录用户名，密码不变。改好后，下次登录要用新用户名。`]
  if (current.free_rename) {
    notes.push('此账号被安全锁定过，本次免费，以后修改需要积分。')
  } else if (current.rename_points_cost > 0) {
    const base = activeDiscount.value ? current.base_rename_points_cost : undefined
    notes.push(`${costText(current.rename_points_cost, base)}，您现在有 ${user.value?.score ?? 0} 积分。`)
  }
  return notes.join('')
})
const renameLabel = computed(() => {
  const cost = account.value?.rename_points_cost ?? 0
  if (account.value?.free_rename) return '免费修改'
  if (!canAffordRename.value) return `积分不足，需要 ${cost} 积分`
  return cost > 0 ? `修改（消耗 ${cost} 积分）` : '保存'
})
const rename = (name: string) =>
  run('rename', async () => {
    const result = await call('post', '/api/miniapp/accounts/{server_id}/rename', {
      path: path.value,
      body: { media_name: name },
      idempotent: true,
    })
    renameOpen.value = false
    void load()
    showResult(result.message, '用户名已修改')
  })

const resetPassword = () =>
  run('password', async () => {
    const confirmed = await confirmDialog({
      title: '重置密码',
      message: '将生成新密码，旧密码立即失效，已登录的设备需要重新登录。',
      confirmText: '重置密码',
    })
    if (!confirmed) return
    const result = await call('post', '/api/miniapp/accounts/{server_id}/reset_password', {
      path: path.value,
      idempotent: true,
    })
    // 重置密码会同时解除安全锁定与登录锁定
    void load()
    void serverBlocks.load()
    showCredentialResult(result, '密码已重置')
  })

const generateCode = () =>
  run('code', async () => {
    await refreshPrices()
    if (!user.value) return
    const base = activeDiscount.value?.apply_generate_code ? user.value.base_renew_score : undefined
    const type = await chooseDialog({
      title: '生成激活码',
      message: `${costText(user.value.generate_code_score, base)}，请选择类型。`,
      choices: [
        { id: 'signup', label: '注册码 · 给他人开通账号' },
        { id: 'renew', label: '续期码 · 延长有效期' },
      ],
    })
    if (!type) return
    const result = await call('post', '/api/miniapp/accounts/{server_id}/generate_code', {
      path: path.value,
      query: { code_type: type },
      idempotent: true,
    })
    void load()
    showCredentialResult(result, '激活码已生成')
  })

const uploadSubtitle = () =>
  run('subtitle', async () => {
    const confirmed = await confirmDialog({
      title: '上传字幕',
      message: '机器人会在私聊中发送上传指引，小程序随后关闭。',
      confirmText: '开始上传',
    })
    if (!confirmed) return
    await call('post', '/api/miniapp/tools/{server_id}/upload_subtitle', { path: path.value })
    closeApp()
  })

const removeAccount = () =>
  run('remove', async () => {
    const bound = account.value?.is_admin_bound
    const confirmed = await confirmDialog({
      title: bound ? '解除绑定？' : '注销账号？',
      message: bound
        ? '只解除与该管理员账号的绑定，媒体服务器上的账号不会被删除。'
        : '您在该服务器上的账号、播放记录和收藏会被彻底删除，无法恢复。',
      confirmText: bound ? '解除绑定' : '永久注销',
      danger: true,
    })
    if (!confirmed) return
    const result = await call('delete', '/api/miniapp/accounts/{server_id}', { path: path.value })
    await router.replace('/')
    showResult(result.message, bound ? '已解除绑定' : '账号已注销')
  })
</script>

<template>
  <main class="page">
    <template v-if="account && user">
      <header class="head">
        <h1 class="page__title">{{ account.server_name }}</h1>
        <StatusBadge :tone="accountTone(account, serverBlock)">{{ accountStatus(account, serverBlock) }}</StatusBadge>
      </header>

      <AppSection v-if="account.is_admin_suspended">
        <p class="notice notice--danger">
          <Ban :size="20" aria-hidden="true" />
          此账号已被管理员停用，暂时无法登录和播放。续期或重置密码不会恢复，请联系管理员。
        </p>
      </AppSection>

      <AppSection v-if="account.is_security_locked">
        <p class="notice notice--danger">
          <ShieldAlert :size="20" aria-hidden="true" />
          为防范数据泄露，此账号已被安全锁定。重置密码并用新密码登录后即可恢复。
          <template v-if="account.free_rename">用户名也可能已经泄露，可以免费修改一次。</template>
        </p>
        <AppCell action tone="accent" title="重置密码" :busy="busy === 'password'" @click="resetPassword" />
        <AppCell v-if="account.free_rename" action tone="accent" title="免费修改用户名" @click="openRename" />
      </AppSection>

      <AppSection v-if="serverBlock === 'login_locked'">
        <p class="notice notice--danger">
          <Lock :size="20" aria-hidden="true" />
          多次输错密码，此账号已被媒体服务器锁定。重置密码并用新密码登录后即可恢复。
        </p>
        <AppCell action tone="accent" title="重置密码" :busy="busy === 'password'" @click="resetPassword" />
      </AppSection>
      <AppSection v-else-if="serverBlock === 'disabled'">
        <p class="notice notice--danger">
          <Ban :size="20" aria-hidden="true" />
          此账号已在媒体服务器上被停用。重置密码不会恢复，请联系管理员。
        </p>
      </AppSection>

      <AppSection title="登录信息">
        <ServerTypeCell :type="account.server_type" />
        <CopyCell
          :title="`${account.server_type} 地址`"
          :value="account.server_url"
          :notice="`已复制地址，播放器中请选 ${account.server_type}`"
        />
        <CopyCell title="用户名" :value="account.media_name" notice="已复制用户名" />
        <AppCell title="有效期至" :value="accountExpiry(account)" />
      </AppSection>

      <AppSection
        v-if="account.enable_traffic || account.enable_watch_time || hasTraffic(account) || account.watch_time_renewal_open"
        title="本周期用量"
        :footer="
          account.enable_traffic || account.enable_watch_time
            ? `用量将在 ${formatDate(account.next_reset_at)} 重置。`
            : undefined
        "
      >
        <MeterCell
          v-if="account.watch_time_renewal_open"
          title="观看度"
          :value="account.watch_time_renewal_eligible ? '100% · 已达标' : formatPercent(watchPercent(account))"
          :percent="watchPercent(account)"
          :tone="account.watch_time_renewal_eligible ? 'ok' : undefined"
          :note="watchStatusText(account)"
        />
        <AppCell
          v-if="account.enable_watch_time"
          title="观看时长"
          :subtitle="`累计 ${formatDuration(account.total_watch_time_seconds)}`"
          :value="formatDuration(account.cycle_watch_time_seconds)"
        />
        <template v-if="hasTraffic(account)">
          <MeterCell
            v-if="percent !== null"
            title="已用流量"
            :value="`${formatBytes(account.cycle_traffic_bytes)} / ${formatBytes(account.traffic_quota_bytes)}`"
            :percent="percent"
            :tone="trafficTone"
            :note="quotaNote"
          />
          <AppCell
            v-else
            title="已用流量"
            :subtitle="[account.enable_traffic ? '不限流量' : '', trafficNote(account)].filter(Boolean).join(' · ')"
            :value="formatBytes(account.cycle_traffic_bytes)"
          />
          <AppCell
            v-if="account.traffic_pack_bytes > 0 || account.traffic_pack_open"
            title="流量包余额"
            :subtitle="
              account.traffic_total_remaining_bytes === null
                ? '总可用流量不限'
                : `总可用流量 ${formatBytes(account.traffic_total_remaining_bytes)}`
            "
            :value="formatBytes(account.traffic_pack_bytes)"
          />
          <AppCell title="累计流量" :value="formatBytes(account.total_traffic_bytes)" />
        </template>
      </AppSection>

      <AppSection
        v-if="showsAutoRenew(account) || canRenew || account.traffic_pack_open"
        title="续期与流量"
        :footer="showsAutoRenew(account) ? autoRenewHint(account) : undefined"
      >
        <SwitchCell
          v-if="showsAutoRenew(account)"
          :model-value="account.auto_renew"
          title="自动续期"
          :save="setAutoRenew"
        />
        <AppCell v-if="canRenew" action :icon="CalendarSync" title="立即续期" :busy="busy === 'renew'" @click="renew">
          <template #value>
            <template v-if="account.watch_time_renewal_eligible">免费</template>
            <PriceTag v-else :cost="user.renew_score" :base="renewBase" :label="discountLabel" />
          </template>
        </AppCell>
        <AppCell
          v-if="account.traffic_pack_open"
          action
          :icon="Package"
          title="兑换流量包"
          :subtitle="`${account.traffic_pack_size_gib} GiB，当期有效`"
          :busy="busy === 'traffic'"
          @click="buyTraffic"
        >
          <template #value>
            <PriceTag
              :cost="account.traffic_pack_cost_score"
              :base="activeDiscount ? account.base_traffic_pack_cost_score : undefined"
              :label="discountLabel"
            />
          </template>
        </AppCell>
      </AppSection>

      <AppSection title="服务">
        <AppCell v-if="account.request_open" :to="`/request/${serverId}`" :icon="Film" title="求片">
          <template #value>
            <PriceTag
              v-if="account.request_points_cost > 0"
              :cost="account.request_points_cost"
              :base="activeDiscount ? account.base_request_points_cost : undefined"
              :label="discountLabel"
            />
            <template v-else>免费</template>
          </template>
        </AppCell>
        <AppCell
          v-if="account.allow_subtitle_upload"
          action
          :icon="Subtitles"
          title="上传字幕"
          :busy="busy === 'subtitle'"
          @click="uploadSubtitle"
        />
        <AppCell
          :to="{ path: '/issues', query: { server: serverId } }"
          :icon="MessageSquareWarning"
          title="报告片源问题"
        />
        <AppCell
          v-if="account.can_generate_code"
          action
          :icon="Ticket"
          title="生成激活码"
          :busy="busy === 'code'"
          @click="generateCode"
        >
          <template #value>
            <PriceTag
              :cost="user.generate_code_score"
              :base="activeDiscount?.apply_generate_code ? user.base_renew_score : undefined"
              :label="discountLabel"
            />
          </template>
        </AppCell>
      </AppSection>

      <AppSection title="账号管理">
        <AppCell :to="`/account/${serverId}/devices`" :icon="MonitorSmartphone" title="登录设备" />
        <AppCell
          v-if="account.rename_open"
          action
          :icon="UserPen"
          title="修改用户名"
          :busy="busy === 'open-rename'"
          @click="openRename"
        >
          <template v-if="account.free_rename || account.rename_points_cost > 0" #value>
            <template v-if="account.free_rename">本次免费</template>
            <PriceTag
              v-else
              :cost="account.rename_points_cost"
              :base="activeDiscount ? account.base_rename_points_cost : undefined"
              :label="discountLabel"
            />
          </template>
        </AppCell>
        <AppCell action :icon="KeyRound" title="重置密码" :busy="busy === 'password'" @click="resetPassword" />
        <AppCell
          v-if="!account.is_admin_bound"
          action
          :icon="EyeOff"
          title="切换 NSFW 权限"
          :busy="busy === 'nsfw'"
          @click="toggleNsfw"
        />
        <!-- 停用期间不能注销，避免删号重新注册绕过管理员的处理 -->
        <AppCell
          v-if="!account.is_admin_suspended || account.is_admin_bound"
          action
          tone="danger"
          :icon="Trash2"
          :title="account.is_admin_bound ? '解除绑定' : '注销账号'"
          :busy="busy === 'remove'"
          @click="removeAccount"
        />
      </AppSection>

      <AppSection v-if="account.tos" title="用户协议">
        <p class="tos prewrap">{{ account.tos }}</p>
      </AppSection>

      <MediaNameSheet
        v-model="renameOpen"
        title="修改用户名"
        :message="renameMessage"
        :submit-label="renameLabel"
        :disabled="!canAffordRename"
        busy-label="正在保存…"
        :busy="busy === 'rename'"
        :current="account.media_name"
        @submit="rename"
      />
    </template>
    <StateView v-else-if="user && !loading" empty="未找到此媒体账号，可能已被注销。" />
    <StateView v-else :loading="loading" :error="error" @retry="load" />
  </main>
</template>

<style scoped>
.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-right: var(--cell-x);
}

.head ~ .section {
  margin-top: var(--gap-section);
}
</style>
