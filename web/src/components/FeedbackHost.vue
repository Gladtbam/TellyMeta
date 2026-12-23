<script setup lang="ts">
import { Copy } from '@lucide/vue'
import { computed, ref, useId } from 'vue'
import { copyText, dialogQueue, toast } from '@/lib/feedback'
import { useOverlay } from '@/lib/overlay'

const id = useId()
const current = computed(() => dialogQueue[0])
const panel = ref<HTMLElement | null>(null)

function choose(choice: string | null) {
  dialogQueue.shift()?.resolve(choice)
}

useOverlay(
  () => Boolean(current.value),
  panel,
  () => choose(null),
)
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div v-if="current" class="dialog">
        <div
          ref="panel"
          class="dialog__panel"
          role="alertdialog"
          aria-modal="true"
          :aria-labelledby="current.title ? `${id}-title` : undefined"
          :aria-describedby="`${id}-message`"
          tabindex="-1"
        >
          <h2 v-if="current.title" :id="`${id}-title`" class="dialog__title">{{ current.title }}</h2>
          <p v-if="current.message" :id="`${id}-message`" class="dialog__message prewrap">{{ current.message }}</p>
          <button
            v-if="current.copyText"
            type="button"
            class="button button--plain button--block"
            @click="copyText(current.copyText)"
          >
            <Copy :size="18" aria-hidden="true" />复制
          </button>
          <div class="dialog__actions" :class="{ 'is-stacked': current.choices.length > 2 }">
            <button
              v-for="choice in current.choices"
              :key="choice.id"
              type="button"
              class="button"
              :class="choice.kind && choice.kind !== 'primary' && `button--${choice.kind}`"
              @click="choose(choice.id)"
            >
              {{ choice.label }}
            </button>
          </div>
        </div>
      </div>
    </Transition>
    <div class="toast-region" role="status" aria-live="polite">
      <Transition name="fade">
        <div v-if="toast" :key="toast.key" class="toast">{{ toast.message }}</div>
      </Transition>
    </div>
  </Teleport>
</template>

<style scoped>
.dialog {
  position: fixed;
  z-index: 200;
  inset: 0;
  display: grid;
  place-items: center;
  padding: calc(var(--inset-top) + 20px) 24px calc(var(--inset-bottom) + 20px);
  overflow-y: auto;
  background: rgba(0, 0, 0, 0.5);
}

.dialog__panel {
  display: grid;
  gap: 12px;
  width: 100%;
  max-width: 380px;
  padding: 22px 20px 20px;
  border-radius: 18px;
  background: var(--surface);
  box-shadow: var(--shadow);
}

.dialog__title {
  font-size: 1.125rem;
  font-weight: 700;
}

.dialog__message {
  user-select: text;
}

.dialog__actions {
  display: flex;
  gap: 10px;
  margin-top: 8px;
}

.dialog__actions.is-stacked {
  flex-direction: column;
}

.dialog__actions .button {
  flex: 1;
  padding-inline: 12px;
}

.toast-region {
  position: fixed;
  z-index: 300;
  right: 16px;
  bottom: calc(var(--inset-bottom) + 88px);
  left: 16px;
  display: grid;
  justify-items: center;
  pointer-events: none;
}

.toast {
  grid-area: 1 / 1;
  max-width: 100%;
  padding: 10px 18px;
  border-radius: 12px;
  background: rgba(28, 32, 38, 0.94);
  color: #fff;
  font-size: 0.9375rem;
  box-shadow: var(--shadow);
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.18s;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>
