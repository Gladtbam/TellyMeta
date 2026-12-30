<script setup lang="ts">
import { computed } from 'vue'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import SelectField from '@/components/SelectField.vue'
import TextField from '@/components/TextField.vue'
import { COMMAND_FILTER_LABELS } from '@/lib/groupFilter'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    command_filter_mode: s.command_filter_mode,
    command_blacklist: s.command_blacklist,
    command_whitelist: s.command_whitelist,
    blocked_messages: s.blocked_messages,
    blocked_keywords: s.blocked_keywords,
  }),
  (form) => call('post', '/api/settings/system/group_filter', { body: form }),
)

const MODES = Object.entries(COMMAND_FILTER_LABELS).map(([value, label]) => ({ value, label }))
const MODE_NOTES = {
  off: '成员可以使用任何指令。',
  blacklist: '只禁止名单中的指令。',
  whitelist: '只允许名单中的指令，其他指令都会触发警告。本 Bot 的指令不受限制，不需要填写。',
}
const penalty = computed(() => {
  if (!system.value.enable_points) return '只记次数'
  return system.value.enable_points_warn ? '同时扣积分' : '只记次数'
})
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection title="指令">
      <SelectField
        v-model="state.form.command_filter_mode"
        label="限制方式"
        :note="MODE_NOTES[state.form.command_filter_mode]"
        :options="MODES"
      />
      <TextField
        v-if="state.form.command_filter_mode === 'blacklist'"
        v-model="state.form.command_blacklist"
        label="指令黑名单"
        placeholder="例如：&#10;play&#10;skip@music_bot"
        note="每行一条。play 禁止所有 Bot 的 /play；play@music_bot 只禁止发给这个 Bot 的；@music_bot 禁止它的全部指令。"
        :rows="5"
        code
      />
      <TextField
        v-if="state.form.command_filter_mode === 'whitelist'"
        v-model="state.form.command_whitelist"
        label="指令白名单"
        placeholder="例如：&#10;play&#10;skip@music_bot"
        note="每行一条。play 允许所有 Bot 的 /play；play@music_bot 只允许发给这个 Bot 的；@music_bot 允许它的全部指令。"
        :rows="5"
        code
      />
    </AppSection>

    <AppSection title="消息黑名单" footer="两项都是每行一条，留空表示不限制。不区分大小写和全半角。">
      <TextField
        v-model="state.form.blocked_messages"
        label="整条消息"
        placeholder="例如：&#10;签到&#10;冒泡"
        note="只发这些字才算违规，标点、表情和重复不影响判断。例如填「签到」，只发「签到！」违规，问「怎么签到」不违规。"
        :rows="5"
      />
      <TextField
        v-model="state.form.blocked_keywords"
        label="包含内容"
        placeholder="例如：&#10;加微信&#10;t.me/joinchat"
        note="出现在消息的任何位置都算违规，适合广告词和链接，不要填日常用语。也会检查图片说明和隐藏的链接。"
        :rows="5"
      />
    </AppSection>

    <AppSection
      title="触发之后"
      footer="只对主群生效，Bot 管理员不受限制。Bot 需要群管理员的「删除消息」权限。"
    >
      <AppCell title="违规消息" value="立即删除" />
      <AppCell to="/settings/points" title="警告一次" :value="penalty" />
    </AppSection>
  </AppForm>
</template>
