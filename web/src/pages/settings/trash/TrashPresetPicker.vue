<script setup lang="ts">
import { Check } from '@lucide/vue'
import { computed, reactive } from 'vue'
import type { TrashOptions } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import { categoryLabel, guideQualities, newChoice, selectedFormatIds } from '@/lib/trash'

const props = defineProps<{
  options: TrashOptions
  /** 没有选择过时为 null，自己挑选格式时为空字符串。 */
  selected: string | null
  serverLabel: string
}>()
defineEmits<{ pick: [id: string]; remove: [] }>()

const categories = computed(() => {
  const found = new Map<string, TrashOptions['profiles']>()
  for (const profile of props.options.profiles) {
    found.set(profile.category, [...(found.get(profile.category) ?? []), profile])
  }
  return [...found].map(([name, profiles]) => ({ name, profiles }))
})
/** 默认展开第一类和已选配置所在的分类。 */
const expanded = reactive(
  new Set([
    categories.value[0]?.name,
    props.options.profiles.find((item) => item.id === props.selected)?.category,
  ]),
)
function toggle(name: string) {
  if (!expanded.delete(name)) expanded.add(name)
}
const countFormats = (guide: TrashOptions['profiles'][number]) =>
  selectedFormatIds(props.options, guide, newChoice(0, guide.id)).length
</script>

<template>
  <div class="stack">
    <AppSection v-if="selected !== null">
      <AppCell
        action
        tone="danger"
        title="不再同步这个质量配置"
        :subtitle="`已经写入的内容会留在 ${serverLabel} 中`"
        @click="$emit('remove')"
      />
    </AppSection>
    <AppSection>
      <button type="button" class="cell preset" :aria-pressed="selected === ''" @click="$emit('pick', '')">
        <span class="cell__body">
          <span class="cell__title preset__name">不用推荐配置，自己挑格式</span>
          <span class="cell__subtitle">
            从指南的 {{ options.formats.length }} 个格式里勾选并设置分数，画质和升级条件保持不变
          </span>
        </span>
        <Check v-if="selected === ''" class="preset__check" :size="20" aria-label="当前选择" />
      </button>
    </AppSection>
    <AppSection v-for="category in categories" :key="category.name">
      <AppCell
        action
        :aria-expanded="expanded.has(category.name)"
        :title="categoryLabel(category.name)"
        :value="`${category.profiles.length} 个`"
        @click="toggle(category.name)"
      />
      <template v-if="expanded.has(category.name)">
        <button
          v-for="guide in category.profiles"
          :key="guide.id"
          type="button"
          class="cell preset"
          :aria-pressed="guide.id === selected"
          @click="$emit('pick', guide.id)"
        >
          <span class="cell__body">
            <span class="cell__title preset__name">{{ guide.name }}</span>
            <span class="cell__subtitle">接受 {{ guideQualities(guide).join('、') }}</span>
            <span class="cell__subtitle">升级到 {{ guide.cutoff }} · {{ countFormats(guide) }} 个格式</span>
          </span>
          <Check v-if="guide.id === selected" class="preset__check" :size="20" aria-label="当前选择" />
        </button>
      </template>
    </AppSection>
  </div>
</template>

<style scoped>
.preset__name {
  font-weight: 600;
}

.preset__check {
  flex: none;
  color: var(--link);
}
</style>
