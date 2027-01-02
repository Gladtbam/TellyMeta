<script setup lang="ts">
import { computed, useTemplateRef } from 'vue'
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import QuickValues from '@/components/QuickValues.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { describeMute, previewWelcome, WELCOME_VARIABLES } from '@/lib/joinWelcome'
import { useSystemForm } from '@/stores/settings'

const state = useSystemForm(
  (s) => ({
    join_welcome_enabled: s.join_welcome_enabled,
    join_welcome_text: s.join_welcome_text,
    welcome_message_keep_minutes: s.welcome_message_keep_minutes,
    join_mute_minutes: s.join_mute_minutes,
  }),
  (form) => call('post', '/api/settings/system/join_welcome', { body: form }),
)

const editor = useTemplateRef('editor')
const preview = computed(() => previewWelcome(state.form.join_welcome_text, state.form.join_mute_minutes ?? 0))
const checkText = (value: string) => {
  if (!value.trim()) return '请填写欢迎内容'
  return value.trim().length > 1000 ? `最多 1000 个字，现在有 ${value.trim().length} 个` : ''
}
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      title="新成员禁言"
      footer="禁言期间可以看消息、使用小程序，但不能发言，也不能参加群里的小游戏、红包和抽奖。由管理员邀请或手动批准的人不受影响。Bot 需要「封禁用户」的管理员权限。"
    >
      <NumberField
        v-model="state.form.join_mute_minutes"
        label="入群后禁言"
        note="从通过验证时算起，到时由 Telegram 自动解除；填 0 则不禁言"
        unit="分钟"
        :min="0"
        :max="43200"
      />
      <QuickValues v-model="state.form.join_mute_minutes" :values="[0, 10, 60, 1440]" :format="describeMute" />
    </AppSection>

    <AppSection
      title="欢迎消息"
      footer="通过入群验证后发到群里。关闭入群验证时，成员入群后直接发送。由管理员邀请或手动批准的人不发送。"
    >
      <SwitchCell v-model="state.form.join_welcome_enabled" title="发送欢迎消息" />
      <template v-if="state.form.join_welcome_enabled">
        <TextField
          ref="editor"
          v-model="state.form.join_welcome_text"
          label="内容"
          placeholder="例如：🎉 欢迎 {昵称} 加入 {群名}！"
          note="可以使用 **粗体** 和 [文字](链接)。没有禁言时，提到「禁言时长」的那一行不显示。"
          :rows="5"
          :validate="checkText"
        />
        <div class="variables" role="group" aria-label="插入到光标处">
          <button
            v-for="variable in WELCOME_VARIABLES"
            :key="variable"
            type="button"
            class="variables__item"
            @click="editor?.insert(variable)"
          >
            {{ `+ ${variable.slice(1, -1)}` }}
          </button>
        </div>
        <NumberField
          v-model="state.form.welcome_message_keep_minutes"
          label="保留时长"
          note="多久后自动删除；填 0 则一直保留"
          unit="分钟"
          :min="0"
          :max="1440"
        />
      </template>
    </AppSection>

    <AppSection v-if="state.form.join_welcome_enabled" title="预览">
      <p class="preview prewrap">
        <template v-if="preview.length">
          <component
            :is="part.isBold ? 'strong' : 'span'"
            v-for="(part, index) in preview"
            :key="index"
            :class="{ preview__link: part.isLink }"
            >{{ part.text }}</component
          >
        </template>
        <span v-else class="preview__empty">没有可以发送的内容</span>
      </p>
    </AppSection>
  </AppForm>
</template>

<style scoped>
.variables {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 0 var(--cell-x) 14px;
}

/* 与上方的输入框是同一项设置，不需要分隔线 */
.section__card > .variables:not(:first-child) {
  border-top: 0;
}

.variables__item {
  min-height: 38px;
  padding: 6px 14px;
  border-radius: 999px;
  background: var(--fill);
  font-size: 0.9375rem;
}

.preview {
  padding: 12px var(--cell-x);
  overflow-wrap: anywhere;
}

.preview__link {
  color: var(--link);
}

.preview__empty {
  color: var(--muted);
}
</style>
