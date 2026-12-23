<script setup lang="ts">
import { computed } from 'vue'
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import TextField from '@/components/TextField.vue'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const enabled = computed(() => system.value.mkvtoolnix_available && system.value.enable_mkv_process)
const state = useSystemForm(
  (s) => ({ mkv_exclude_keywords: s.mkv_exclude_keywords }),
  (form) => call('post', '/api/settings/system/mkv_exclude_keywords', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      :footer="
        system.mkvtoolnix_available
          ? '导入新文件后自动删除不需要的内封字幕。每台 Sonarr / Radarr 还可以单独关闭。'
          : '未检测到 mkvtoolnix，请先在运行环境中安装。'
      "
    >
      <SystemSwitch
        setting="enable_mkv_process"
        title="自动清理 MKV 字幕"
        :disabled="!system.mkvtoolnix_available"
      />
    </AppSection>
    <AppSection v-if="enabled" title="跳过规则">
      <TextField
        v-model="state.form.mkv_exclude_keywords"
        label="排除关键词"
        note="文件路径包含任一关键词时跳过清理，用逗号或换行分隔。"
        placeholder="例如：VCB-Studio, Remux"
        :rows="4"
      />
    </AppSection>
  </AppForm>
</template>
