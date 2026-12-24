<script setup lang="ts">
import { ChevronRight, LoaderCircle } from '@lucide/vue'
import { type Component, computed } from 'vue'
import { RouterLink, type RouteLocationRaw } from 'vue-router'

const props = defineProps<{
  title?: string
  subtitle?: string
  value?: string | number
  icon?: Component
  /** 跳转目标；与 `action` 二选一，都不传则为静态行。 */
  to?: RouteLocationRaw
  /** 可点击执行操作的行。 */
  action?: boolean
  tone?: 'danger' | 'accent'
  disabled?: boolean
  busy?: boolean
}>()

const tag = computed(() => (props.to ? RouterLink : props.action ? 'button' : 'div'))
const attrs = computed(() => {
  if (props.to) return { to: props.to }
  if (props.action) return { type: 'button', disabled: props.disabled || props.busy }
  return {}
})
</script>

<template>
  <component
    :is="tag"
    v-bind="attrs"
    class="cell"
    :class="[tone && `cell--${tone}`, { 'is-disabled': disabled }]"
  >
    <slot name="icon">
      <component :is="icon" v-if="icon" class="cell__icon" :size="22" :stroke-width="1.75" aria-hidden="true" />
    </slot>
    <span class="cell__body">
      <span class="cell__title"><slot>{{ title }}</slot></span>
      <span v-if="subtitle || $slots.subtitle" class="cell__subtitle">
        <slot name="subtitle">{{ subtitle }}</slot>
      </span>
    </span>
    <span v-if="value !== undefined || $slots.value" class="cell__value">
      <slot name="value">{{ value }}</slot>
    </span>
    <LoaderCircle v-if="busy" class="cell__chevron spin" :size="18" aria-label="处理中" />
    <ChevronRight v-else-if="to || (action && !tone)" class="cell__chevron" :size="18" aria-hidden="true" />
  </component>
</template>

<style>
.spin {
  animation: spin 0.9s linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
