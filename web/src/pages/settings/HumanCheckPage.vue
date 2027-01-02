<script setup lang="ts">
import { ref, watch } from 'vue'
import { call, errorMessage } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import CopyCell from '@/components/CopyCell.vue'
import HumanCheck from '@/components/HumanCheck.vue'
import SecretField from '@/components/SecretField.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { findInvalidControl } from '@/lib/form'
import { haptic, openLink } from '@/lib/telegram'
import { settings, useSystem } from '@/stores/settings'

const system = useSystem()
const hostname = window.location.hostname
const siteKey = ref('')
const secretKey = ref('')
/** 正在用填写的密钥试做一次验证。 */
const isChecking = ref(false)
watch([siteKey, secretKey], () => {
  isChecking.value = false
})

const root = ref<HTMLFormElement | null>(null)
const check = ref<InstanceType<typeof HumanCheck> | null>(null)
const { busy, run } = useAction()

function startCheck() {
  const control = root.value && findInvalidControl(root.value)
  if (control) control.focus()
  else isChecking.value = true
}

const save = (body: { turnstile_site_key: string; turnstile_secret_key: string; token: string }) =>
  call('post', '/api/settings/system/human_check', { body })

const enable = (token: string) =>
  run('enable', async () => {
    try {
      const result = await save({
        turnstile_site_key: siteKey.value,
        turnstile_secret_key: secretKey.value,
        token,
      })
      haptic.success()
      showResult(result.message, '真人验证已启用')
    } catch (e) {
      check.value?.fail(errorMessage(e))
      return
    }
    await settings.system.load()
    siteKey.value = secretKey.value = ''
  })

const disable = () =>
  run('disable', async () => {
    const confirmed = await confirmDialog({
      title: '停用真人验证？',
      message: '入群改用图片验证码，抢注册名额不再需要验证。两个密钥会被删除，以后启用需要重新填写。',
      confirmText: '停用',
      danger: true,
    })
    if (!confirmed) return
    const result = await save({ turnstile_site_key: '', turnstile_secret_key: '', token: '' })
    await settings.system.load()
    showResult(result.message, '真人验证已停用')
  })
</script>

<template>
  <div class="stack page-body">
    <template v-if="system.turnstile_site_key">
      <AppSection
        footer="申请入群，以及在「开放、限时、限量」注册的服务器上注册时，需要在小程序中完成真人验证。无法连接 Cloudflare 的人可以在验证页面请管理员批准入群。"
      >
        <AppCell title="状态">
          <template #value><StatusBadge tone="ok">已启用</StatusBadge></template>
        </AppCell>
        <CopyCell title="站点密钥" :value="system.turnstile_site_key" />
      </AppSection>
      <AppSection footer="需要更换密钥时，先停用再重新填写。">
        <AppCell action tone="danger" title="停用" :busy="busy === 'disable'" @click="disable" />
      </AppSection>
    </template>

    <form v-else ref="root" class="stack" novalidate @submit.prevent="startCheck">
      <AppSection title="用途">
        <p class="text">
          由 Cloudflare Turnstile 判断打开小程序的是真人还是脚本，真人通常不用答题。启用后，申请入群时代替图片验证码，抢注册名额时也需要完成。它能挡住大多数脚本，但挡不住有人亲自操作的账号。
        </p>
      </AppSection>

      <AppSection
        title="准备"
        footer="Turnstile 免费。验证时，用户的设备会直接连接 Cloudflare；连不上的人可以请管理员批准入群。"
      >
        <AppCell
          action
          tone="accent"
          title="打开 Cloudflare"
          subtitle="登录后进入 Turnstile，添加一个小组件"
          @click="openLink('https://dash.cloudflare.com/?to=/:account/turnstile')"
        />
        <CopyCell title="主机名" note="填到小组件的「主机名管理」中" :value="hostname" />
      </AppSection>

      <AppSection title="密钥" footer="填完后需要您亲自通过一次验证，确认两个密钥可用才会启用。">
        <TextField v-model="siteKey" label="站点密钥（Site Key）" placeholder="0x4AAAA…" required />
        <SecretField
          v-model="secretKey"
          label="密钥（Secret Key）"
          :configured="false"
          placeholder="0x4AAAA…"
          required
        />
      </AppSection>

      <AppSection v-if="isChecking" title="验证">
        <HumanCheck ref="check" setup :site-key="siteKey.trim()" @token="$event && enable($event)" />
      </AppSection>
      <button v-else type="submit" class="button button--block">验证并启用</button>
    </form>
  </div>
</template>

<style scoped>
.page-body {
  margin-top: var(--gap-section);
}

.text {
  padding: 12px var(--cell-x);
  font-size: 0.9375rem;
}
</style>
