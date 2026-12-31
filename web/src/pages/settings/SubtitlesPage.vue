<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import { useSystemForm } from '@/stores/settings'

const state = useSystemForm(
  (s) => ({
    subtitle_daily_uploads: s.subtitle_daily_uploads,
    subtitle_daily_mb: s.subtitle_daily_mb,
  }),
  (form) => call('post', '/api/settings/system/subtitles', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      title="每人每天的上限"
      footer="0 表示不限。Bot 管理员不受限制；程序重启后，当天的数量重新计算。是否允许上传字幕，在每台媒体服务器的「功能」里设置。"
    >
      <NumberField
        v-model="state.form.subtitle_daily_uploads"
        label="上传次数"
        note="没有成功写入的上传也算一次"
        unit="次"
        :min="0"
        :max="1000"
      />
      <NumberField
        v-model="state.form.subtitle_daily_mb"
        label="写入大小"
        note="按解压后写入媒体库的大小计算"
        unit="MB"
        :min="0"
        :max="100000"
      />
    </AppSection>
  </AppForm>
</template>
