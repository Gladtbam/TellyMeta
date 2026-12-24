<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { TrashFormatGroup, TrashOptions, TrashProfileChoice } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { findInvalidControl } from '@/lib/form'
import { groupsOf, isFixed, isGroupOn, setChoice } from '@/lib/trash'
import TrashQualityFields from './TrashQualityFields.vue'
import TrashScoreFields from './TrashScoreFields.vue'

const props = defineProps<{
  profile: { id: number; name: string }
  options: TrashOptions
  serverLabel: string
}>()
const open = defineModel<boolean>({ required: true })
const choices = defineModel<TrashProfileChoice[]>('choices', { required: true })

const choice = computed(() => choices.value.find((item) => item.profile_id === props.profile.id))
const guide = computed(() => props.options.profiles.find((item) => item.id === choice.value?.guide_id))
const groups = computed(() => (guide.value ? groupsOf(props.options, guide.value.id) : []))

const guideId = computed({
  get: () => choice.value?.guide_id ?? null,
  set: (value) => {
    const others = choices.value.filter((item) => item.profile_id !== props.profile.id)
    // 各推荐配置的画质、格式与评分不同，更换后从指南的默认值开始
    const added = { profile_id: props.profile.id, sync_qualities: true, reset_unmatched: false }
    choices.value = value === null ? others : [...others, { ...added, guide_id: value }]
  },
})
const guideOptions = computed(() => {
  const list = [
    { value: null as string | null, label: '不同步' },
    ...props.options.profiles.map((item) => ({ value: item.id as string | null, label: item.name })),
  ]
  if (choice.value && !guide.value) list.push({ value: choice.value.guide_id, label: '已从指南移除，请重新选择' })
  return list
})
const syncQualities = computed({
  get: () => choice.value?.sync_qualities !== false,
  set: (value) => {
    if (choice.value) choice.value.sync_qualities = value
  },
})

/** 展开了可选格式的分组。 */
const expanded = ref(new Set<string>())
watch(open, () => expanded.value.clear())
const toggleExpanded = (id: string) => {
  if (!expanded.value.delete(id)) expanded.value.add(id)
}

function setGroup(group: TrashFormatGroup, value: boolean) {
  if (choice.value) setChoice((choice.value.groups ??= {}), group.id, value, group.default)
}
function setFormat(format: TrashFormatGroup['formats'][number], value: boolean) {
  if (choice.value) setChoice((choice.value.formats ??= {}), format.id, value, format.default)
}
const isLocked = (format: TrashFormatGroup['formats'][number]) => guide.value !== undefined && isFixed(guide.value, format)
const isFormatOn = (format: TrashFormatGroup['formats'][number]) =>
  isLocked(format) || (choice.value?.formats?.[format.id] ?? format.default)

const root = ref<HTMLElement | null>(null)
function finish() {
  const invalid = root.value && findInvalidControl(root.value)
  if (invalid) invalid.focus()
  else open.value = false
}
</script>

<template>
  <BottomSheet v-model="open" :title="profile.name">
    <div ref="root" class="stack">
      <AppSection>
        <SelectField v-model="guideId" label="同步为" :options="guideOptions" stacked />
        <p v-if="guide?.description" class="description prewrap">{{ guide.description }}</p>
        <SwitchCell
          v-if="guide"
          v-model="syncQualities"
          title="同步画质与升级条件"
          :subtitle="`关闭后只同步格式和评分，保留您在 ${serverLabel} 中的画质设置`"
        />
      </AppSection>

      <TrashQualityFields v-if="guide && choice && syncQualities" :key="guide.id" v-model="choice" :guide="guide" />

      <AppSection
        v-if="groups.length"
        title="可选格式"
        :footer="`推荐配置固定包含 ${guide?.format_ids.length} 个格式，这里是额外的可选项，已按指南的默认值选好。名称和说明为指南原文。`"
      >
        <template v-for="group in groups" :key="group.id">
          <SwitchCell
            class="group"
            :model-value="choice !== undefined && isGroupOn(choice, group)"
            :title="group.name"
            :subtitle="group.description"
            @update:model-value="setGroup(group, $event)"
          />
          <template v-if="choice && isGroupOn(choice, group)">
            <AppCell
              action
              :aria-expanded="expanded.has(group.id)"
              :title="expanded.has(group.id) ? '收起' : '选择格式'"
              :value="`${group.formats.filter(isFormatOn).length} / ${group.formats.length}`"
              @click="toggleExpanded(group.id)"
            />
            <template v-if="expanded.has(group.id)">
              <SwitchCell
                v-for="format in group.formats"
                :key="format.id"
                class="format"
                :model-value="isFormatOn(format)"
                :title="format.name"
                :subtitle="isLocked(format) ? '固定包含，不需要时可以将评分改为 0' : undefined"
                :disabled="isLocked(format)"
                @update:model-value="setFormat(format, $event)"
              />
            </template>
          </template>
        </template>
      </AppSection>

      <TrashScoreFields
        v-if="guide && choice"
        :key="`scores-${guide.id}`"
        v-model="choice"
        :guide="guide"
        :options="options"
        :server-label="serverLabel"
      />
    </div>

    <template #footer>
      <button type="button" class="button" @click="finish">完成</button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.description {
  padding: 12px var(--cell-x);
  color: var(--muted);
  font-size: 0.875rem;
}

.group :deep(.cell__subtitle) {
  white-space: pre-line;
}

.format {
  padding-left: calc(var(--cell-x) * 2);
}
</style>
