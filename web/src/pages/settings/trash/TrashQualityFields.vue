<script setup lang="ts">
import { ArrowUp } from '@lucide/vue'
import { computed, ref } from 'vue'
import type { TrashGuideProfile, TrashProfileChoice } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { MAX_SCORE } from '@/lib/trash'

const props = defineProps<{ guide: TrashGuideProfile }>()
const choice = defineModel<TrashProfileChoice>({ required: true })

const guideEnabled = computed(() => props.guide.qualities.filter((item) => item.allowed).map((item) => item.name))
/** 启用的画质，从最优到最差。 */
const enabled = computed(() => choice.value.qualities ?? guideEnabled.value)
function setEnabled(names: string[]) {
  choice.value.qualities = JSON.stringify(names) === JSON.stringify(guideEnabled.value) ? null : names
}
const toggle = (name: string, on: boolean) =>
  setEnabled(on ? [...enabled.value, name] : enabled.value.filter((item) => item !== name))
function moveUp(index: number) {
  const names = [...enabled.value]
  names.splice(index - 1, 0, ...names.splice(index, 1))
  setEnabled(names)
}
const rows = computed(() => {
  const known = new Map(props.guide.qualities.map((item) => [item.name, item.members.join('、')]))
  const names = [...enabled.value, ...[...known.keys()].filter((name) => !enabled.value.includes(name))]
  return names.map((name, index) => ({
    name,
    note: known.get(name) ?? '已从指南中移除',
    on: index < enabled.value.length,
  }))
})
const expanded = ref(false)

const cutoff = computed({
  get: () => choice.value.cutoff ?? props.guide.cutoff,
  set: (value) => (choice.value.cutoff = value === props.guide.cutoff ? null : value),
})
const cutoffOptions = computed(() => {
  const list = enabled.value.map((name) => ({ value: name, label: name }))
  return enabled.value.includes(cutoff.value)
    ? list
    : [...list, { value: cutoff.value, label: `${cutoff.value}（未启用）` }]
})
const upgradeAllowed = computed({
  get: () => choice.value.upgrade_allowed ?? props.guide.upgrade_allowed,
  set: (value) => (choice.value.upgrade_allowed = value === props.guide.upgrade_allowed ? null : value),
})
const languageOptions = computed(() => [
  { value: null, label: `跟随指南（${props.guide.language}）` },
  { value: 'Original' as const, label: '影片原始语言' },
  { value: 'Any' as const, label: '不限语言' },
])
</script>

<template>
  <AppSection title="画质与升级条件" footer="灰色为指南的数值，留空则跟随指南。改过的部分不会再被指南更新覆盖。">
    <AppCell
      action
      :aria-expanded="expanded"
      title="启用的画质"
      :subtitle="enabled.join('、')"
      :value="choice.qualities ? '已修改' : ''"
      @click="expanded = !expanded"
    />
    <template v-if="expanded">
      <p class="hint">越靠上越优先，点箭头上移。</p>
      <div v-for="(row, index) in rows" :key="row.name" class="quality">
        <SwitchCell
          class="quality__switch"
          :model-value="row.on"
          :title="row.name"
          :subtitle="row.note"
          @update:model-value="toggle(row.name, $event)"
        />
        <button
          v-if="row.on"
          type="button"
          class="quality__up"
          :disabled="index === 0"
          :aria-label="`提高 ${row.name} 的优先级`"
          @click="moveUp(index)"
        >
          <ArrowUp :size="18" aria-hidden="true" />
        </button>
      </div>
    </template>
    <SwitchCell v-model="upgradeAllowed" title="允许升级已有文件" />
    <SelectField v-model="cutoff" label="画质升级到" :options="cutoffOptions" />
    <NumberField
      :model-value="choice.cutoff_format_score ?? null"
      label="评分升级到"
      optional
      :min="-MAX_SCORE"
      :max="MAX_SCORE"
      :placeholder="String(guide.cutoff_format_score)"
      @update:model-value="choice.cutoff_format_score = $event"
    />
    <NumberField
      :model-value="choice.min_upgrade_format_score ?? null"
      label="每次升级至少提高"
      optional
      :min="1"
      :max="MAX_SCORE"
      :placeholder="String(guide.min_upgrade_format_score)"
      @update:model-value="choice.min_upgrade_format_score = $event"
    />
    <NumberField
      :model-value="choice.min_format_score ?? null"
      label="最低评分"
      optional
      :min="-MAX_SCORE"
      :max="MAX_SCORE"
      :placeholder="String(guide.min_format_score)"
      note="低于这个分数的版本不会下载"
      @update:model-value="choice.min_format_score = $event"
    />
    <SelectField
      v-if="guide.language"
      :model-value="choice.language ?? null"
      label="语言"
      :options="languageOptions"
      @update:model-value="choice.language = $event"
    />
  </AppSection>
</template>

<style scoped>
.hint {
  padding: 10px var(--cell-x) 10px calc(var(--cell-x) * 2);
  color: var(--muted);
  font-size: 0.8125rem;
}

.quality {
  display: flex;
  align-items: center;
}

.quality__switch {
  flex: 1;
  min-width: 0;
  padding-left: calc(var(--cell-x) * 2);
}

.quality__up {
  display: grid;
  flex: none;
  place-items: center;
  width: 44px;
  height: 44px;
  margin-right: 4px;
  color: var(--link);
}

.quality__up:disabled {
  color: var(--muted);
  opacity: 0.4;
}
</style>
