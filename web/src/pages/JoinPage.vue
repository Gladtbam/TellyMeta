<script setup lang="ts">
import { CircleCheck, CircleX } from '@lucide/vue'
import { computed, ref } from 'vue'
import { call } from '@/api/client'
import type { JoinPage } from '@/api/types'
import AppSection from '@/components/AppSection.vue'
import JoinNotice from '@/components/JoinNotice.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { showDialog } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { closeApp, haptic } from '@/lib/telegram'

const { data: page, error, load } = createResource(() => call('post', '/api/miniapp/join/open'))
void load()

const { busy, run } = useAction()
const result = ref<{ success: boolean; message: string } | null>(null)
/** 每次重新阅读须知时递增，使倒计时和选项从头开始。 */
const attempt = ref(0)

const goal = computed(() => (page.value?.is_join_request ? '自动批准入群' : '可以在群内发言'))
const lead = computed(() =>
  page.value?.step === 'notice'
    ? `请在 ${page.value.timeout_minutes} 分钟内读完须知并完成验证，通过后${goal.value}。`
    : `最后一步：选择正确答案，通过后${goal.value}。只有一次机会。`,
)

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
      <AppSection v-else-if="page.captcha" class="join-step" title="验证码">
        <div class="captcha">
          <img class="captcha__image" :src="page.captcha.image" alt="一道算术题的图片" width="200" height="70" />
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
  grid-template-columns: 1fr 1fr;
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
