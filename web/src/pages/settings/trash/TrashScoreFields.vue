<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TrashGuideProfile, TrashOptions, TrashProfileChoice } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { groupsOf, guideScore, MAX_SCORE, selectedFormatIds } from '@/lib/trash'

const MAX_RESULTS = 20

const props = defineProps<{ guide: TrashGuideProfile; options: TrashOptions; serverLabel: string }>()
const choice = defineModel<TrashProfileChoice>({ required: true })

// --- 评分 ---

const expanded = ref(false)
const scored = computed(() => {
  const selected = new Set(selectedFormatIds(props.options, props.guide, choice.value))
  return props.options.formats
    .filter((format) => selected.has(format.id))
    .map((format) => ({ ...format, guideScore: guideScore(format, props.guide.score_set) }))
})
const customized = computed(() => scored.value.filter((format) => format.id in (choice.value.scores ?? {})).length)
function setScore(id: string, value: number | null) {
  const scores = (choice.value.scores ??= {})
  if (value === null) delete scores[id]
  else scores[id] = value
}

// --- 另外添加的格式 ---

const added = computed(() => choice.value.extra_formats ?? [])
/** 推荐配置和它的可选分组都没有的格式。 */
const others = computed(() => {
  const included = new Set([
    ...props.guide.format_ids,
    ...groupsOf(props.options, props.guide.id).flatMap((group) => group.formats.map((format) => format.id)),
  ])
  return props.options.formats.filter((format) => !included.has(format.id))
})
const keyword = ref('')
const matches = computed(() => {
  const text = keyword.value.trim().toLowerCase()
  return text ? others.value.filter((item) => !added.value.includes(item.id) && item.name.toLowerCase().includes(text)) : []
})
const listed = computed(() => [
  ...others.value.filter((item) => added.value.includes(item.id)),
  ...matches.value.slice(0, MAX_RESULTS),
])
const searchNote = computed(() => {
  if (!keyword.value.trim()) return `还有 ${others.value.length - added.value.length} 个格式可以添加，名称为指南原文`
  if (!matches.value.length) return listed.value.length ? '' : '没有找到其他格式'
  return matches.value.length > MAX_RESULTS ? `共 ${matches.value.length} 个，只显示前 ${MAX_RESULTS} 个` : ''
})
function setAdded(id: string, on: boolean) {
  choice.value.extra_formats = on ? [...added.value, id] : added.value.filter((item) => item !== id)
}
</script>

<template>
  <AppSection title="另外添加格式">
    <TextField v-model="keyword" label="搜索指南中的格式" placeholder="例如 FLAC" :note="searchNote" />
    <SwitchCell
      v-for="format in listed"
      :key="format.id"
      :model-value="added.includes(format.id)"
      :title="format.name"
      :subtitle="`指南评分 ${guideScore(format, guide.score_set)}`"
      @update:model-value="setAdded(format.id, $event)"
    />
  </AppSection>

  <AppSection title="评分" footer="灰色为指南的分数，留空则跟随指南；填 0 表示不计分。改过的分数不会再被指南更新覆盖。">
    <AppCell
      action
      :aria-expanded="expanded"
      title="调整评分"
      :subtitle="`共 ${scored.length} 个格式`"
      :value="customized ? `已修改 ${customized} 项` : ''"
      @click="expanded = !expanded"
    />
    <template v-if="expanded">
      <NumberField
        v-for="format in scored"
        :key="format.id"
        :model-value="choice.scores?.[format.id] ?? null"
        :label="format.name"
        optional
        :min="-MAX_SCORE"
        :max="MAX_SCORE"
        :placeholder="String(format.guideScore)"
        @update:model-value="setScore(format.id, $event)"
      />
    </template>
    <SwitchCell
      :model-value="choice.reset_unmatched ?? false"
      title="其他格式归零"
      :subtitle="`将上面没有的格式改为 0 分，包括您自己在 ${serverLabel} 中添加的`"
      @update:model-value="choice.reset_unmatched = $event"
    />
  </AppSection>
</template>
