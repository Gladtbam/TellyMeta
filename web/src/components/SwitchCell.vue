<script setup lang="ts">
import { type Component, nextTick, ref, watch } from 'vue'
import { showError } from '@/lib/feedback'

const props = defineProps<{
  title: string
  subtitle?: string
  icon?: Component
  disabled?: boolean
  /** 传入时开关即时保存：先更新界面，失败则还原并提示。 */
  save?: (next: boolean) => Promise<unknown>
}>()
const model = defineModel<boolean>({ required: true })

const checked = ref(model.value)
const saving = ref(false)
watch(model, (value) => (checked.value = value))

async function onChange() {
  const next = checked.value
  if (!props.save) {
    model.value = next
    return
  }
  saving.value = true
  try {
    await props.save(next)
    // 等父级更新后，以保存后的实际状态为准
    await nextTick()
    checked.value = model.value
  } catch (e) {
    checked.value = !next
    showError(e)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <label class="cell" :class="{ 'is-disabled': disabled }">
    <component :is="icon" v-if="icon" class="cell__icon" :size="22" :stroke-width="1.75" aria-hidden="true" />
    <span class="cell__body">
      <span class="cell__title">{{ title }}</span>
      <span v-if="subtitle || $slots.subtitle" class="cell__subtitle">
        <slot name="subtitle">{{ subtitle }}</slot>
      </span>
    </span>
    <input
      v-model="checked"
      class="switch"
      type="checkbox"
      role="switch"
      :disabled="disabled || saving"
      @change="onChange"
    />
  </label>
</template>

<style scoped>
.switch {
  position: relative;
  flex: none;
  width: 48px;
  height: 28px;
  margin: 0;
  border-radius: 14px;
  background: var(--fill-strong);
  cursor: pointer;
  appearance: none;
  transition: background 0.18s;
}

.switch::after {
  content: '';
  position: absolute;
  top: 3px;
  left: 3px;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
  transition: transform 0.18s;
}

.switch:checked {
  background: var(--accent);
}

.switch:checked::after {
  transform: translateX(20px);
}

.switch:disabled {
  cursor: default;
  opacity: 0.6;
}
</style>
