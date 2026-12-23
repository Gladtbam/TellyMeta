<script setup lang="ts" generic="T extends string">
import { nextTick, ref, watch } from 'vue'

const props = defineProps<{ tabs: { id: T; label: string }[]; label: string }>()
const model = defineModel<T>({ required: true })
const list = ref<HTMLElement | null>(null)

/** 方向键切换标签，符合 tablist 的键盘约定。 */
async function move(step: number) {
  const index = props.tabs.findIndex((tab) => tab.id === model.value)
  const next = props.tabs[(index + step + props.tabs.length) % props.tabs.length]
  if (!next) return
  model.value = next.id
  await nextTick()
  list.value?.querySelector<HTMLElement>('[aria-selected="true"]')?.focus()
}

watch(model, async () => {
  await nextTick()
  list.value
    ?.querySelector('[aria-selected="true"]')
    ?.scrollIntoView({ block: 'nearest', inline: 'center', behavior: 'smooth' })
})
</script>

<template>
  <div
    ref="list"
    class="tabs"
    role="tablist"
    :aria-label="label"
    @keydown.right.prevent="move(1)"
    @keydown.left.prevent="move(-1)"
  >
    <button
      v-for="tab in tabs"
      :key="tab.id"
      type="button"
      role="tab"
      class="tabs__item"
      :aria-selected="tab.id === model"
      :tabindex="tab.id === model ? 0 : -1"
      @click="model = tab.id"
    >
      {{ tab.label }}
    </button>
  </div>
</template>

<style scoped>
.tabs {
  display: flex;
  gap: 4px;
  margin-top: 16px;
  padding: 4px;
  overflow-x: auto;
  border-radius: 12px;
  background: var(--fill);
  scrollbar-width: none;
}

.tabs::-webkit-scrollbar {
  display: none;
}

.tabs__item {
  flex: 1 0 auto;
  min-height: 38px;
  padding: 6px 10px;
  border-radius: 9px;
  color: var(--muted);
  font-size: 0.9375rem;
  text-align: center;
  white-space: nowrap;
}

.tabs__item[aria-selected='true'] {
  background: var(--surface);
  color: var(--text);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.12);
}

.tabs__item:focus-visible {
  outline-offset: -2px;
}
</style>
