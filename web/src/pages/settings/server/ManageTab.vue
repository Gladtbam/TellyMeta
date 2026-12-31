<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { call } from '@/api/client'
import type { MediaAdminAccount, ServerConfig } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { serverKind } from '@/lib/server'
import { telegramUser } from '@/lib/telegram'
import { settings } from '@/stores/settings'

const props = defineProps<{ server: ServerConfig }>()
const router = useRouter()
const path = computed(() => ({ server_id: props.server.id }))
const kind = computed(() => serverKind(props.server.server_type))

const admins = createResource(() =>
  call('get', '/api/settings/servers/{server_id}/admin_accounts', { path: path.value }),
)
if (kind.value === 'media') void admins.load()

function bindingText(account: MediaAdminAccount): string {
  if (account.is_admin_bound) {
    return account.owner_id === telegramUser?.id ? '已绑定到您' : `已绑定到用户 ${account.owner_id}`
  }
  return account.owner_id ? `已是用户 ${account.owner_id} 的成员账号` : '未绑定'
}

const { busy, run } = useAction()
const bind = (account: MediaAdminAccount) =>
  run(account.media_id, async () => {
    const confirmed = await confirmDialog({
      title: '绑定管理员账号？',
      message: `「${account.media_name}」会绑定到您的 Telegram 账号，之后可以在小程序中重置它的密码。`,
      confirmText: '绑定到我',
    })
    if (!confirmed) return
    try {
      const result = await call('post', '/api/settings/servers/{server_id}/admin_accounts', {
        path: path.value,
        body: { media_id: account.media_id },
      })
      showResult(result.message, '已绑定')
    } finally {
      void admins.load()
    }
  })

const unbind = (account: MediaAdminAccount) =>
  run(account.media_id, async () => {
    const confirmed = await confirmDialog({
      title: '解除绑定？',
      message: `「${account.media_name}」会与用户 ${account.owner_id} 解除绑定，媒体服务器上的账号不会被删除。`,
      confirmText: '解除绑定',
      danger: true,
    })
    if (!confirmed || account.owner_id == null) return
    try {
      const result = await call('delete', '/api/settings/servers/{server_id}/admin_accounts/{owner_id}', {
        path: { ...path.value, owner_id: account.owner_id },
      })
      showResult(result.message, '已解除绑定')
    } finally {
      void admins.load()
    }
  })

const rebuild = () =>
  run('rebuild', async () => {
    const confirmed = await confirmDialog({
      title: '重建全部 NFO？',
      message: '会重新生成这台服务器上所有媒体的 NFO 文件，耗时较长，并会占用大量 TMDB 请求配额。',
      confirmText: '开始重建',
    })
    if (!confirmed) return
    const result = await call('post', '/api/settings/servers/{server_id}/rebuild_metadata', { path: path.value })
    showResult(result.message, '已开始重建')
  })

const remove = () =>
  run('remove', async () => {
    const confirmed = await confirmDialog({
      title: `删除 ${props.server.name}？`,
      message:
        'Bot 中与这台服务器有关的账号绑定、媒体库绑定和通知设置会一并删除，无法恢复；还没处理的求片会关闭并退回积分。服务器上的账号和文件不受影响。',
      confirmText: '删除服务器',
      danger: true,
    })
    if (!confirmed) return
    const result = await call('delete', '/api/settings/servers/{server_id}', { path: path.value })
    void settings.servers.load()
    await router.replace('/settings')
    showResult(result.message, '服务器已删除')
  })
</script>

<template>
  <AppSection
    v-if="kind === 'media'"
    title="服务器管理员账号"
    footer="安装服务器时创建的管理员账号不是由 Bot 注册的。绑定到您本人后，才能在小程序中重置密码，并受安全锁定保护。绑定后长期有效。"
  >
    <StateView
      v-if="!admins.data.value?.length"
      :loading="admins.loading.value"
      :error="admins.error.value"
      empty="没有找到管理员账号"
      @retry="admins.load"
    />
    <AppCell
      v-for="account in admins.data.value"
      :key="account.media_id"
      :title="account.media_name"
      :subtitle="bindingText(account)"
    >
      <template v-if="account.is_admin_bound || account.owner_id == null" #value>
        <button
          type="button"
          class="text-button"
          :disabled="busy !== null"
          :aria-label="`${account.is_admin_bound ? '解除绑定' : '绑定到我'}：${account.media_name}`"
          @click="account.is_admin_bound ? unbind(account) : bind(account)"
        >
          {{ account.is_admin_bound ? '解除绑定' : '绑定到我' }}
        </button>
      </template>
    </AppCell>
  </AppSection>

  <AppSection v-if="kind === 'arr'" title="维护">
    <AppCell
      title="TRaSH Guides 同步"
      subtitle="从推荐配置同步质量配置、文件大小与命名"
      :to="`/settings/servers/${server.id}/trash`"
    />
    <AppCell
      action
      title="重建全部 NFO"
      :subtitle="server.allow_nfo ? '元数据有误或更换语言后使用' : '需要先在「处理」中开启生成 NFO'"
      :disabled="!server.allow_nfo"
      :busy="busy === 'rebuild'"
      @click="rebuild"
    />
  </AppSection>

  <AppSection title="删除">
    <AppCell action tone="danger" title="删除此服务器" :busy="busy === 'remove'" @click="remove" />
  </AppSection>
</template>
