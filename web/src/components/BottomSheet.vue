<script setup lang="ts">
import { X } from '@lucide/vue'
import { ref, useId } from 'vue'
import { dialogQueue } from '@/lib/feedback'
import { useOverlay } from '@/lib/overlay'

defineProps<{ title: string }>()
const open = defineModel<boolean>({ required: true })

const id = useId()
const panel = ref<HTMLElement | null>(null)
const close = () => {
  open.value = false
}
useOverlay(() => open.value, panel, close)
</script>

<template>
  <Teleport to="body">
    <Transition name="sheet">
      <div v-if="open" class="sheet" :inert="dialogQueue.length > 0" @click.self="close">
        <div
          ref="panel"
          class="sheet__panel"
          role="dialog"
          aria-modal="true"
          :aria-labelledby="id"
          tabindex="-1"
        >
          <header class="sheet__head">
            <h2 :id="id" class="sheet__title">{{ title }}</h2>
            <button type="button" class="sheet__close" aria-label="关闭" @click="close">
              <X :size="20" aria-hidden="true" />
            </button>
          </header>
          <div class="sheet__body stack"><slot /></div>
          <footer v-if="$slots.footer" class="sheet__foot"><slot name="footer" /></footer>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.sheet {
  position: fixed;
  z-index: 100;
  inset: 0;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  background: rgba(0, 0, 0, 0.45);
}

.sheet__panel {
  display: flex;
  flex-direction: column;
  width: 100%;
  max-width: 640px;
  max-height: calc(100% - var(--inset-top) - 24px);
  border-radius: 20px 20px 0 0;
  background: var(--bg);
}

.sheet__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 12px 12px 28px;
}

.sheet__title {
  font-size: 1.125rem;
  font-weight: 700;
}

.sheet__close {
  display: grid;
  flex: none;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 50%;
  color: var(--muted);
}

.sheet__body {
  overflow-y: auto;
  padding: 0 12px 20px;
  overscroll-behavior: contain;
}

.sheet__body:last-child {
  padding-bottom: calc(var(--inset-bottom) + 24px);
}

.sheet__foot {
  display: flex;
  gap: 10px;
  padding: 12px 12px calc(var(--inset-bottom) + 12px);
  border-top: 1px solid var(--line);
}

.sheet__foot > :deep(.button) {
  flex: 1;
}

.sheet-enter-active,
.sheet-leave-active {
  transition: opacity 0.2s;
}

.sheet-enter-active .sheet__panel,
.sheet-leave-active .sheet__panel {
  transition: transform 0.24s cubic-bezier(0.2, 0.8, 0.2, 1);
}

.sheet-enter-from,
.sheet-leave-to {
  opacity: 0;
}

.sheet-enter-from .sheet__panel,
.sheet-leave-to .sheet__panel {
  transform: translateY(100%);
}
</style>
