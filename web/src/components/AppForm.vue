<script setup lang="ts">
import { nextTick, ref } from 'vue'
import { findInvalidControl } from '@/lib/form'

const props = defineProps<{ dirty: boolean; saving: boolean; saveLabel?: string }>()
const emit = defineEmits<{
  save: []
  reset: []
  /** 校验未通过；出错项可能位于未显示的标签页中。 */
  invalid: [control: HTMLElement]
}>()

const root = ref<HTMLFormElement | null>(null)

/** 校验通过返回 true，供保存以外的提交动作复用。 */
async function validate(): Promise<boolean> {
  const control = root.value && findInvalidControl(root.value)
  if (!control) return true
  emit('invalid', control)
  await nextTick()
  control.focus({ preventScroll: true })
  control.scrollIntoView({ block: 'center', behavior: 'smooth' })
  return false
}

async function onSubmit() {
  if (props.dirty && (await validate())) emit('save')
}

defineExpose({ validate })
</script>

<template>
  <form ref="root" class="form stack" novalidate @submit.prevent="onSubmit">
    <slot />
    <Transition name="savebar">
      <div v-if="dirty" class="savebar">
        <slot name="actions" :submit="onSubmit">
          <button type="button" class="button button--plain" :disabled="saving" @click="$emit('reset')">还原</button>
          <button type="submit" class="button savebar__main" :disabled="saving">
            {{ saving ? '正在保存…' : (saveLabel ?? '保存') }}
          </button>
        </slot>
      </div>
    </Transition>
  </form>
</template>

<style scoped>
.savebar {
  position: sticky;
  z-index: 10;
  bottom: calc(var(--inset-bottom) + 10px);
  display: flex;
  gap: 8px;
  padding: 8px;
  border-radius: 16px;
  background: var(--surface);
  box-shadow: var(--shadow);
}

.savebar__main,
.savebar :slotted(.button--grow) {
  flex: 1;
}

.savebar-enter-active,
.savebar-leave-active {
  transition:
    opacity 0.18s,
    transform 0.18s;
}

.savebar-enter-from,
.savebar-leave-to {
  opacity: 0;
  transform: translateY(16px);
}
</style>
