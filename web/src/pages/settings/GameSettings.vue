<script setup lang="ts">
import { ChevronDown } from '@lucide/vue'
import { ref, useId } from 'vue'

/** 一种小游戏的开关与设置，设置默认收起。 */
defineProps<{ title: string; note?: string }>()
const enabled = defineModel<boolean>({ required: true })

const id = useId()
const expanded = ref(false)
</script>

<template>
  <!-- 收起的设置没有通过校验时展开，才能看到是哪一项 -->
  <div @invalid.capture="expanded = true">
    <div class="cell">
      <button
        type="button"
        class="toggle"
        :aria-expanded="enabled && expanded"
        :aria-controls="id"
        :disabled="!enabled"
        @click="expanded = !expanded"
      >
        <span class="cell__body">
          <span class="cell__title">{{ title }}</span>
          <span class="cell__subtitle">{{ enabled ? note : '已关闭' }}</span>
        </span>
        <ChevronDown v-if="enabled" class="toggle__arrow" :size="18" aria-hidden="true" />
      </button>
      <input v-model="enabled" class="switch" type="checkbox" role="switch" :aria-label="title" />
    </div>
    <div v-if="enabled" v-show="expanded" :id="id" class="fields"><slot /></div>
  </div>
</template>

<style scoped>
.toggle {
  display: flex;
  flex: 1;
  align-items: center;
  gap: 8px;
  min-width: 0;
  text-align: left;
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

@media (prefers-reduced-motion: reduce) {
  .toggle__arrow {
    transition: none;
  }
}
</style>
