<script setup lang="ts">
import { ChevronDown } from '@lucide/vue'
import { useId } from 'vue'

/** 点击后在下方展开设置的行。 */
defineProps<{
  title: string
  subtitle?: string
  value?: string
  /** 不能展开，例如功能已关闭。 */
  disabled?: boolean
}>()
const expanded = defineModel<boolean>({ required: true })
const id = useId()
</script>

<template>
  <!-- 收起的设置没有通过校验时展开，才能看到是哪一项 -->
  <div @invalid.capture="expanded = true">
    <div class="cell">
      <button
        type="button"
        class="toggle"
        :aria-expanded="!disabled && expanded"
        :aria-controls="id"
        :disabled="disabled"
        @click="expanded = !expanded"
      >
        <span class="cell__body">
          <span class="cell__title">{{ title }}</span>
          <span v-if="subtitle" class="cell__subtitle">{{ subtitle }}</span>
        </span>
        <span v-if="value" class="cell__value">{{ value }}</span>
        <ChevronDown v-if="!disabled" class="toggle__arrow" :size="18" aria-hidden="true" />
      </button>
      <slot name="trailing" />
    </div>
    <div v-if="!disabled" v-show="expanded" :id="id" class="fields"><slot /></div>
  </div>
</template>

<style scoped>
/* 占满整行，点到边缘也能展开 */
.toggle {
  display: flex;
  flex: 1;
  align-items: center;
  align-self: stretch;
  gap: 8px;
  min-width: 0;
  margin: -10px 0 -10px calc(-1 * var(--cell-x));
  padding: 10px 0 10px var(--cell-x);
  text-align: left;
}

.toggle:only-child {
  margin-right: calc(-1 * var(--cell-x));
  padding-right: var(--cell-x);
}

.toggle:focus-visible {
  outline-offset: -2px;
}

.toggle:disabled {
  color: inherit;
}

.toggle__arrow {
  flex: none;
  color: var(--muted);
  transition: transform 0.18s;
}

[aria-expanded='true'] > .toggle__arrow {
  transform: rotate(180deg);
}

.fields {
  border-top: 1px solid var(--line);
  background: var(--fill);
}

.fields > :deep(* + *) {
  border-top: 1px solid var(--line);
}
</style>
