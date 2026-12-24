<script setup lang="ts">
import { computed } from 'vue'
import type { ServerConfig } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import CopyCell from '@/components/CopyCell.vue'
import NumberField from '@/components/NumberField.vue'
import SecretField from '@/components/SecretField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { formatDuration } from '@/lib/format'
import { isPrivateUrl, SERVER_TYPE_LABELS, serverKind } from '@/lib/server'
import { settings } from '@/stores/settings'
import type { ServerForm } from './form'

const props = defineProps<{ server: ServerConfig | null }>()
const form = defineModel<ServerForm>({ required: true })

const kind = computed(() => serverKind(form.value.server_type))
const typeOptions = Object.entries(SERVER_TYPE_LABELS).map(([value, label]) => ({ value, label }))
const downloaders = computed(() => [
  { value: null, label: '不关联' },
  ...(settings.servers.data.value ?? [])
    .filter((server) => server.server_type === 'qbittorrent')
    .map((server) => ({ value: server.id, label: server.name })),
])

const publicUrlNote = computed(() =>
  isPrivateUrl(form.value.url) && !form.value.public_url.trim()
    ? '访问地址是内网地址，用户在外面打不开，请在这里填写他们登录时使用的地址。'
    : '用户登录时使用的地址。留空则与访问地址相同。',
)

const webhook = computed(() => {
  if (!props.server || kind.value === 'downloader') return null
  const { server_type: type, webhook_token: token } = props.server
  const url = `${window.location.origin}/webhook/${type}`
  // Emby 不支持自定义请求头，只能在地址中携带令牌
  if (type === 'emby') {
    return { url: token ? `${url}?token=${encodeURIComponent(token)}` : url, token: '' }
  }
  return { url, token: token ?? '' }
})
</script>

<template>
  <AppSection>
    <SwitchCell v-model="form.is_enabled" title="启用服务器" />
    <SelectField v-if="!server" v-model="form.server_type" label="类型" :options="typeOptions" />
    <AppCell v-else title="类型" :value="SERVER_TYPE_LABELS[server.server_type]" />
    <TextField v-model="form.name" label="名称" placeholder="显示给用户的名称" required />
    <TextField
      v-model="form.url"
      type="url"
      :label="kind === 'media' ? '访问地址' : '地址'"
      placeholder="http://127.0.0.1:8096"
      :note="kind === 'media' ? '程序连接服务器用。在同一台机器或局域网时，可以填内网地址。' : undefined"
      required
    />
    <TextField
      v-if="kind === 'media'"
      v-model="form.public_url"
      type="url"
      label="对外地址"
      placeholder="https://emby.example.com"
      :note="publicUrlNote"
    />
    <TextField
      v-if="kind === 'downloader'"
      v-model="form.qb_username"
      label="用户名"
      note="使用 API Key 登录时留空。"
    />
    <SecretField
      v-model="form.api_key"
      :label="kind === 'downloader' ? '密码或 API Key' : 'API Key'"
      :configured="Boolean(server)"
      required
    />
  </AppSection>

  <AppSection v-if="kind === 'downloader'" title="做种">
    <NumberField
      v-model="form.qb_torrent_limit"
      label="默认做种时长"
      :note="`${formatDuration((form.qb_torrent_limit ?? 0) * 60)}后停止做种`"
      unit="分钟"
      :min="1"
    />
  </AppSection>
  <AppSection v-if="kind === 'arr'" title="下载器" footer="关联后，可以跟踪这台服务器发起的下载。">
    <SelectField v-model="form.qb_server_id" label="qBittorrent" :options="downloaders" />
  </AppSection>

  <AppSection v-if="webhook" title="Webhook">
    <CopyCell title="Webhook 地址" :value="webhook.url" notice="已复制地址" />
    <template v-if="webhook.token">
      <CopyCell
        title="请求头"
        :value="`X-Webhook-Token: ${webhook.token}`"
        notice="已复制请求头"
      />
      <CopyCell title="仅令牌值" :value="webhook.token" notice="已复制令牌" />
    </template>
    <template #footer>
      <template v-if="webhook.token">
        在 {{ SERVER_TYPE_LABELS[form.server_type] }} 的 Webhook 设置中填写地址，并添加请求头。名称和值分开填写时，名称为
        X-Webhook-Token。也可以使用 Authorization: Bearer 加令牌。
      </template>
      <template v-else>地址中包含令牌，请勿公开。填写到 Emby 的 Webhook 设置中即可。</template>
    </template>
  </AppSection>
</template>
