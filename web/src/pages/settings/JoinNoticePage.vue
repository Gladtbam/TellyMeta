<script setup lang="ts">
import { ShieldOff } from '@lucide/vue'
import { computed, ref } from 'vue'
import { call } from '@/api/client'
import type { JoinNoticeContent } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import JoinNotice from '@/components/JoinNotice.vue'
import NumberField from '@/components/NumberField.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { showToast } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    join_notice_enabled: s.join_notice_enabled,
    join_notice_text: s.join_notice_text,
    join_notice_url: s.join_notice_url,
    join_notice_seconds: s.join_notice_seconds,
    join_notice_question: s.join_notice_question,
    join_notice_answer: s.join_notice_answer,
    join_notice_wrong_answers: s.join_notice_wrong_answers,
  }),
  (form) => call('post', '/api/settings/system/join_notice', { body: form }),
)

const checkUrl = (value: string) =>
  !value.trim() || /^https?:\/\/[^\s/]+/i.test(value.trim()) ? '' : '请填写以 http:// 或 https:// 开头的完整地址'

const isPreviewing = ref(false)
const preview = computed<JoinNoticeContent>(() => {
  const form = state.form
  const wrong = form.join_notice_wrong_answers.split('\n').map((line) => line.trim())
  return {
    text: form.join_notice_text.trim(),
    url: form.join_notice_url.trim(),
    wait_seconds: form.join_notice_seconds ?? 0,
    question: form.join_notice_question.trim(),
    options: [...new Set([form.join_notice_answer.trim(), ...wrong])].filter(Boolean),
  }
})
function finishPreview() {
  isPreviewing.value = false
  showToast('预览结束，答案不会被检查')
}

const { data: guard, error: guardError, load: loadGuard } = createResource(() =>
  call('get', '/api/settings/join_guard'),
)
void loadGuard()
const { busy, run } = useAction()
const allowGuard = () =>
  run('allow', async () => {
    guard.value = await call('post', '/api/settings/join_guard')
  })
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection v-if="!system.enable_verification">
      <p class="notice notice--warn">
        <ShieldOff :size="20" aria-hidden="true" />
        <span>入群验证已关闭，新成员不会看到须知。请先返回上一页打开「入群验证」。</span>
      </p>
    </AppSection>

    <AppSection title="内容" footer="正文和链接至少填写一项。只对新成员生效，已经在群里的人不受影响。">
      <SwitchCell
        v-model="state.form.join_notice_enabled"
        title="入群前必须阅读"
        subtitle="读完须知后才能完成验证"
      />
      <TextField
        v-model="state.form.join_notice_text"
        label="须知正文"
        placeholder="例如：&#10;1. 禁止发送广告&#10;2. 求片请使用小程序"
        note="正文中的网址可以点击。没入群的人看不到群内消息，需要把内容复制到这里。"
        :rows="8"
      />
      <TextField
        v-model="state.form.join_notice_url"
        type="url"
        label="链接"
        placeholder="https://example.com/rules"
        note="填写后必须点开才能继续。只能知道对方打开了链接，不能确认是否看完。"
        :validate="checkUrl"
      />
    </AppSection>

    <AppSection title="确认读完" footer="答案应当只能在须知中找到。答错后要重新阅读并重新计时，不计入验证失败次数。">
      <NumberField
        v-model="state.form.join_notice_seconds"
        label="最短阅读时长"
        :note="`填 0 则不限。验证时限是 ${system.verification_timeout_minutes} 分钟，至少要留出 1 分钟答题。`"
        unit="秒"
        :min="0"
        :max="300"
      />
      <TextField
        v-model="state.form.join_notice_question"
        label="题目（可选）"
        placeholder="例如：在哪里求片？"
      />
      <TextField v-model="state.form.join_notice_answer" label="正确答案" placeholder="例如：小程序" />
      <TextField
        v-model="state.form.join_notice_wrong_answers"
        label="错误答案"
        placeholder="例如：&#10;群里直接发&#10;私聊管理员"
        note="每行一个，最多 5 个。选项会打乱顺序显示。"
        :rows="3"
      />
      <AppCell
        action
        tone="accent"
        title="预览"
        :disabled="!preview.text && !preview.url"
        @click="isPreviewing = true"
      />
    </AppSection>

    <AppSection title="申请入群时直接弹出">
      <template v-if="guard">
        <AppCell title="状态">
          <template #value>
            <StatusBadge :tone="guard.is_allowed && guard.is_assigned ? 'ok' : 'warn'">
              {{ guard.is_allowed && guard.is_assigned ? '已就绪' : '未就绪' }}
            </StatusBadge>
          </template>
        </AppCell>
        <AppCell
          v-if="!guard.is_allowed"
          action
          tone="accent"
          title="允许 Bot 审核新成员"
          subtitle="修改 Bot 在 Telegram 中的设置，只需要操作一次"
          :busy="busy === 'allow'"
          @click="allowGuard"
        />
      </template>
      <AppCell
        v-if="!guard || !guard.is_allowed || !guard.is_assigned"
        action
        title="重新检查"
        :subtitle="guardError || undefined"
        :busy="!guard && !guardError"
        @click="loadGuard"
      />
      <template #footer>
        <template v-if="guard?.is_allowed && !guard.is_assigned">
          还差一步：用群主账号打开群的「管理员」，点进本 Bot，允许它用自己的界面审核新成员。Telegram 电脑版需要 6.9 或更高版本。
        </template>
        <template v-else-if="guard?.is_assigned && guard.is_allowed">
          对方点「申请加入」后会直接看到须知。弹不出来时，自动改为私聊发送入口。
        </template>
        <template v-else>未就绪时，由 Bot 私聊发送「阅读入群须知」按钮，其他功能不受影响。</template>
      </template>
    </AppSection>
  </AppForm>

  <BottomSheet v-model="isPreviewing" title="预览">
    <JoinNotice :notice="preview" @confirm="finishPreview" />
  </BottomSheet>
</template>
