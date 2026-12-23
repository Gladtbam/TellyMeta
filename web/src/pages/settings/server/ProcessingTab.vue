<script setup lang="ts">
import { computed } from 'vue'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { useSystem } from '@/stores/settings'
import type { ServerForm } from './form'

const form = defineModel<ServerForm>({ required: true })
const system = useSystem()
const mkvAvailable = computed(() => system.value.mkvtoolnix_available && system.value.enable_mkv_process)
</script>

<template>
  <AppSection title="导入后">
    <SwitchCell v-model="form.allow_nfo" title="生成 NFO" />
    <SwitchCell v-if="mkvAvailable" v-model="form.enable_mkv_process" title="清理 MKV 字幕" />
  </AppSection>

  <AppSection
    v-for="(mapping, index) in form.path_mappings"
    :key="index"
    :title="index === 0 ? '路径映射' : undefined"
  >
    <TextField v-model="mapping.remote" label="服务器上的路径" placeholder="/data/media" required code />
    <TextField v-model="mapping.local" label="Bot 能访问的路径" placeholder="/mnt/media" required code />
    <AppCell action tone="danger" title="删除此映射" @click="form.path_mappings.splice(index, 1)" />
  </AppSection>
  <AppSection
    :title="form.path_mappings.length ? undefined : '路径映射'"
    footer="Sonarr 或 Radarr 与 Bot 看到的文件路径不同时需要填写，例如分别运行在不同的容器中。"
  >
    <AppCell
      action
      tone="accent"
      title="添加路径映射"
      @click="form.path_mappings.push({ remote: '', local: '' })"
    />
  </AppSection>
</template>
