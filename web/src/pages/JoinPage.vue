<script setup lang="ts">
import { CircleCheck, CircleX } from '@lucide/vue'
import { computed, ref } from 'vue'
import { call, errorMessage } from '@/api/client'
import type { JoinPage } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import HumanCheck from '@/components/HumanCheck.vue'
import JoinNotice from '@/components/JoinNotice.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showDialog } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { closeApp, haptic } from '@/lib/telegram'

const { data: page, error, load } = createResource(() => call('post', '/api/miniapp/join/open'))
void load()

const { busy, run } = useAction()
const result = ref<{ success: boolean; message: string } | null>(null)
/** 每次重新阅读须知时递增，使倒计时和选项从头开始。 */
const attempt = ref(0)

const goal = computed(() => (page.value?.is_join_request ? '自动批准入群' : '就能留在群里'))
const lead = computed(() => {
  if (page.value?.step === 'notice') {
    return `请在 ${page.value.timeout_minutes} 分钟内读完须知并完成验证，通过后${goal.value}。`
  }
  return page.value?.human_check
    ? `最后一步：确认您是真人，通过后${goal.value}。`
    : `最后一步：算出图中算式的结果，答对后${goal.value}。只有一次机会。`
})

function show(next: JoinPage) {
  page.value = next
  attempt.value += 1
  window.scrollTo(0, 0)
}

const confirmNotice = (answer: string, isLinkOpened: boolean) =>
  run('notice', async () => {
    const next = await call('post', '/api/miniapp/join/notice', {
      body: { answer, is_link_opened: isLinkOpened },
    })
    show(next)
    if (next.message) {
      haptic.error()
      void showDialog(next.message)
    } else haptic.success()
  })

const answerCaptcha = (answer: string) =>
  run(`captcha-${answer}`, async () => {
    let outcome: { success: boolean; message: string }
    try {
      outcome = await call('post', '/api/miniapp/join/captcha', { body: { answer }, allowFailure: true })
    } catch (e) {
      // 没收到结果时可能已经处理完毕，重新读取进度，不能直接当作失败
      await load()
      throw e
    }
    if (outcome.success) haptic.success()
    else {
      haptic.error()
      // Telegram 暂时故障时验证仍然有效，可以再次作答
      const next = await call('post', '/api/miniapp/join/open')
      if (next.step !== 'none') {
        show(next)
        void showDialog(outcome.message)
        return
      }
    }
    result.value = outcome
  })

const check = ref<InstanceType<typeof HumanCheck> | null>(null)
const submitHumanCheck = (token: string) =>
  run('human', async () => {
    let message: string
    try {
      const outcome = await call('post', '/api/miniapp/join/human_check', { body: { token }, allowFailure: true })
      if (outcome.success) {
        haptic.success()
        result.value = outcome
        return
      }
      message = outcome.message
    } catch (e) {
      message = errorMessage(e)
    }
    haptic.error()
    // 没有通过不算答错，验证可能仍未结束；没收到结果时也可能已经通过
    const next = await call('post', '/api/miniapp/join/open')
    if (next.step === 'none') result.value = { success: false, message }
    else if (next.human_check) {
      page.value = next
      check.value?.fail(message)
    } else {
      show(next)
      void showDialog(message)
    }
  })

const requestHelp = () =>
  run('help', async () => {
    const confirmed = await confirmDialog({
      title: '请管理员批准？',
      message: '会把您的 Telegram 名字和 ID 发给管理员，由管理员决定是否通过。能自己完成验证时，不需要使用。',
      confirmText: '发送请求',
    })
    if (!confirmed) return
    const outcome = await call('post', '/api/miniapp/join/help', { allowFailure: true })
    if (outcome.success && page.value) page.value.is_help_requested = true
    void showDialog(outcome.message)
  })
</script>

<template>
  <main class="page">
    <StateView v-if="!page" :error="error" loading @retry="load" />

    <div v-else-if="result || page.step === 'none'" class="outcome" role="status">
      <CircleCheck v-if="result?.success" class="is-ok" :size="56" :stroke-width="1.5" aria-hidden="true" />
      <CircleX v-else-if="result" class="is-bad" :size="56" :stroke-width="1.5" aria-hidden="true" />
      <h1 class="page__title">
        {{ result ? (result.success ? '验证通过' : '未通过验证') : '没有待完成的入群验证' }}
      </h1>
      <p class="page__lead">
        {{ result?.message ?? '申请可能已经处理完毕，或超过了时限。需要入群时，请重新申请加入群组。' }}
      </p>
      <button type="button" class="button button--block outcome__close" @click="closeApp">关闭</button>
    </div>

    <template v-else>
      <h1 class="page__title">{{ page.is_join_request ? `加入 ${page.chat_title}` : `${page.chat_title} 入群验证` }}</h1>
      <p class="page__lead">{{ lead }}</p>
      <JoinNotice
        v-if="page.notice"
        :key="attempt"
        class="join-step"
        :notice="page.notice"
        :busy="busy !== null"
        @confirm="confirmNotice"
      />
      <AppSection v-else-if="page.human_check" class="join-step" title="真人验证">
        <HumanCheck
          ref="check"
          :site-key="page.human_check.site_key"
          @token="$event && submitHumanCheck($event)"
        />
      </AppSection>
      <AppSection v-else-if="page.captcha" class="join-step" title="验证码">
        <div class="captcha">
          <img class="captcha__image" :src="page.captcha.image" alt="一道算术题的图片" width="240" height="84" />
          <div class="captcha__options">
            <button
              v-for="option in page.captcha.options"
              :key="option"
              type="button"
              class="button button--plain"
              :disabled="busy !== null"
              @click="answerCaptcha(option)"
            >
              {{ busy === `captcha-${option}` ? '…' : option }}
            </button>
          </div>
        </div>
      </AppSection>
      <AppSection v-if="page.step === 'captcha'" title="遇到困难？">
        <AppCell
          v-if="page.is_help_requested"
          title="已请管理员处理"
          subtitle="等待期间不会超时，您也可以继续尝试验证"
        />
        <AppCell
          v-else
          action
          title="请管理员批准"
          subtitle="看不清图片，或无法加载验证时使用"
          :busy="busy === 'help'"
          @click="requestHelp"
        />
      </AppSection>
    </template>
  </main>
</template>

<style scoped>
.join-step {
  margin-top: var(--gap-section);
}

.captcha {
  display: grid;
  gap: 16px;
  justify-items: center;
  padding: 20px var(--cell-x);
}

.captcha__image {
  border-radius: var(--radius-small);
}

.captcha__options {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 10px;
  width: 100%;
}

.captcha__options .button {
  font-size: 1.125rem;
  font-variant-numeric: tabular-nums;
}

.outcome {
  display: grid;
  justify-items: center;
  padding-top: 14vh;
  text-align: center;
}

.outcome svg {
  margin-bottom: 16px;
}

.is-ok {
  color: var(--ok);
}

.is-bad {
  color: var(--danger);
}

.outcome__close {
  margin-top: 28px;
}
</style>
