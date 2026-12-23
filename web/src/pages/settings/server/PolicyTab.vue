<script setup lang="ts">
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import type { ServerForm } from './form'

const PERMISSIONS = [
  { key: 'enable_media_playback', label: '播放媒体' },
  { key: 'enable_video_transcoding', label: '视频转码' },
  { key: 'enable_audio_transcoding', label: '音频转码' },
  { key: 'enable_playback_remuxing', label: '转封装（Remux）' },
  { key: 'enable_content_downloading', label: '下载媒体' },
  { key: 'enable_remote_access', label: '远程访问' },
  { key: 'enable_remote_control', label: '控制他人的设备' },
] as const

const form = defineModel<ServerForm>({ required: true })

function validateExtraJson(raw: string): string {
  if (!raw.trim()) return ''
  try {
    const value: unknown = JSON.parse(raw)
    if (value && typeof value === 'object' && !Array.isArray(value)) return ''
    return '需要填写 JSON 对象，例如 {"EnablePublicSharing": false}'
  } catch {
    return '不是有效的 JSON，请检查引号和逗号'
  }
}
</script>

<template>
  <AppSection footer="开启后，新注册的账号会使用下面的权限。修改后可以选择同时应用到已有账号。">
    <SwitchCell v-model="form.policy.enabled" title="使用权限模板" />
  </AppSection>
  <template v-if="form.policy.enabled">
    <AppSection title="允许用户">
      <SwitchCell
        v-for="item in PERMISSIONS"
        :key="item.key"
        v-model="form.policy[item.key]"
        :title="item.label"
      />
    </AppSection>
    <AppSection title="限制" footer="0 表示不限。">
      <NumberField
        v-model="form.policy.max_bitrate_mbps"
        label="远程码率上限"
        unit="Mbps"
        :min="0"
        step="any"
      />
      <NumberField
        v-model="form.policy.max_concurrent_streams"
        :label="form.server_type === 'jellyfin' ? '同时登录会话' : '同时播放数'"
        unit="个"
        :min="0"
      />
      <SwitchCell v-model="form.policy.is_hidden" title="在登录页隐藏用户" />
    </AppSection>
    <AppSection title="高级">
      <TextField
        v-model="form.policy.extra_json"
        label="其他 UserPolicy 字段（JSON，可选）"
        note="只填写需要覆盖的字段。管理员权限、停用状态、媒体库授权和认证方式不能在这里修改。"
        placeholder='{"EnablePublicSharing": false}'
        :rows="3"
        :validate="validateExtraJson"
        code
      />
    </AppSection>
  </template>
</template>
