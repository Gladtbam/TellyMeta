<script setup lang="ts">
import { computed } from 'vue'
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import ChipGroup from '@/components/ChipGroup.vue'
import NumberField from '@/components/NumberField.vue'
import { SUBTITLE_FORMATS } from '@/lib/subtitles'
import { useSystemForm } from '@/stores/settings'

const state = useSystemForm(
  (s) => ({
    subtitle_formats: s.subtitle_formats,
    subtitle_daily_uploads: s.subtitle_daily_uploads,
    subtitle_daily_mb: s.subtitle_daily_mb,
  }),
  (form) => call('post', '/api/settings/system/subtitles', { body: form }),
)
// 保持固定顺序，取消后重新勾选不会被当成修改
const formats = computed({
  get: () => state.form.subtitle_formats,
  set: (selected) => {
    state.form.subtitle_formats = SUBTITLE_FORMATS.map((format) => format.value).filter((value) =>
      selected.includes(value),
    )
  },
})
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      title="允许的格式"
      footer="对所有人生效，包括 Bot 管理员。扩展名和文件的实际内容都要是选中的格式，改扩展名绕不过去。"
    >
      <ChipGroup
        v-model="formats"
        label="可以上传的字幕"
        :options="SUBTITLE_FORMATS"
        required="至少选择一种格式"
      />
    </AppSection>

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
