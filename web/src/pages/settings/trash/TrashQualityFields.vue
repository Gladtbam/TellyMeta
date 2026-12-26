<script setup lang="ts">
import { ArrowUp, X } from '@lucide/vue'
import { computed, ref, useId } from 'vue'
import type { TrashGuideProfile, TrashProfileChoice, TrashServerProfile } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import GuideNumberInput from '@/components/GuideNumberInput.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { guideQualities, MAX_SCORE } from '@/lib/trash'

const props = defineProps<{
  guide: TrashGuideProfile
  /** 服务器的当前数值；无法连接时为空。 */
  current: TrashServerProfile | null
  serverLabel: string
}>()
const choice = defineModel<TrashProfileChoice>({ required: true })
const id = useId()

const syncQualities = computed({
  get: () => choice.value.sync_qualities !== false,
  set: (value) => (choice.value.sync_qualities = value),
})
/** 服务器的数值与写入后不同时，说明现在是多少。 */
function now(before: string | number | null | undefined, after: string | number | null): string | undefined {
  if (!props.current || before === null || before === undefined || before === after) return undefined
  return `${props.serverLabel} 现为 ${before === '' ? '空' : before}`
}
const allowText = (value: boolean) => (value ? '允许' : '不允许')

// --- 画质 ---

const guideEnabled = computed(() => guideQualities(props.guide))
/** 启用的画质，从最优到最差。 */
const enabled = computed(() => choice.value.qualities ?? guideEnabled.value)
const known = computed(() => new Map(props.guide.qualities.map((item) => [item.name, item.members.join('、')])))
const disabled = computed(() => [...known.value.keys()].filter((name) => !enabled.value.includes(name)))
const showDisabled = ref(false)
function setEnabled(names: string[]) {
  choice.value.qualities = JSON.stringify(names) === JSON.stringify(guideEnabled.value) ? null : names
}
const add = (name: string) => setEnabled([...enabled.value, name])
const remove = (name: string) => setEnabled(enabled.value.filter((item) => item !== name))
function moveUp(index: number) {
  const names = [...enabled.value]
  names.splice(index - 1, 0, ...names.splice(index, 1))
  setEnabled(names)
}

// --- 升级条件 ---

const cutoff = computed({
  get: () => choice.value.cutoff ?? props.guide.cutoff,
  set: (value) => (choice.value.cutoff = value === props.guide.cutoff ? null : value),
})
const cutoffOptions = computed(() => {
  const list = enabled.value.map((name) => ({ value: name, label: name }))
  return enabled.value.includes(cutoff.value)
    ? list
    : [...list, { value: cutoff.value, label: `${cutoff.value}（不在接受的画质中）` }]
})
const upgradeAllowed = computed({
  get: () => choice.value.upgrade_allowed ?? props.guide.upgrade_allowed,
  set: (value) => (choice.value.upgrade_allowed = value === props.guide.upgrade_allowed ? null : value),
})
const NUMBERS = [
  { key: 'min_format_score', label: '最低总分', help: '总分低于它的版本不会下载', min: -MAX_SCORE },
  { key: 'cutoff_format_score', label: '总分升级到', help: '达到后不再因为分数而升级', min: -MAX_SCORE },
  { key: 'min_upgrade_format_score', label: '每次升级至少提高', help: '', min: 1 },
] as const

const LANGUAGES: Record<string, string> = { Original: '影片原始语言', Any: '不限语言' }
const languageLabel = (name: string) => LANGUAGES[name] ?? name
const languageOptions = computed(() => [
  { value: null, label: `跟随指南（${languageLabel(props.guide.language ?? '')}）` },
  { value: 'Original' as const, label: '影片原始语言' },
  { value: 'Any' as const, label: '不限语言' },
])
const languageNote = computed(() =>
  now(
    props.current?.language && languageLabel(props.current.language),
    languageLabel(choice.value.language ?? props.guide.language ?? ''),
  ),
)
</script>

<template>
  <div class="stack">
    <AppSection>
      <SwitchCell
        v-model="syncQualities"
        title="同步画质与升级条件"
        :subtitle="`关闭后只同步格式与分数，这一页保留 ${serverLabel} 中的设置`"
      />
    </AppSection>

    <template v-if="syncQualities">
      <AppSection title="接受的画质" footer="越靠上越优先。">
        <template #action>
          <button v-if="choice.qualities" type="button" class="text-button" @click="choice.qualities = null">
            改回指南的画质
          </button>
        </template>
        <div v-for="(name, index) in enabled" :key="name" class="quality">
          <span class="quality__rank">{{ index + 1 }}</span>
          <span class="cell__body">
            <span class="cell__title">{{ name }}</span>
            <span v-if="known.get(name) !== ''" class="cell__subtitle">{{ known.get(name) ?? '已从指南中移除' }}</span>
          </span>
          <button
            type="button"
            class="quality__button"
            :disabled="index === 0"
            :aria-label="`提高 ${name} 的优先级`"
            @click="moveUp(index)"
          >
            <ArrowUp :size="18" aria-hidden="true" />
          </button>
          <button type="button" class="quality__button" :aria-label="`不接受 ${name}`" @click="remove(name)">
            <X :size="18" aria-hidden="true" />
          </button>
        </div>
        <p v-if="!enabled.length" class="empty">至少要接受一种画质</p>
        <p v-if="current && current.qualities.join() !== enabled.join()" class="empty">
          {{ serverLabel }} 现为 {{ current.qualities.join('、') || '空' }}
        </p>
        <AppCell
          v-if="disabled.length"
          action
          :aria-expanded="showDisabled"
          title="添加其他画质"
          :value="`${disabled.length} 种`"
          @click="showDisabled = !showDisabled"
        />
        <template v-if="showDisabled">
          <AppCell
            v-for="name in disabled"
            :key="name"
            :title="name"
            :subtitle="known.get(name) || undefined"
          >
            <template #value>
              <button type="button" class="text-button" :aria-label="`接受 ${name}`" @click="add(name)">添加</button>
            </template>
          </AppCell>
        </template>
      </AppSection>

      <AppSection title="升级条件" footer="加粗的数字是您自己改过的，清空可改回指南的数值。">
        <SwitchCell
          v-model="upgradeAllowed"
          title="允许升级已有文件"
          :subtitle="now(current && allowText(current.upgrade_allowed), allowText(upgradeAllowed))"
        />
        <SelectField v-model="cutoff" label="画质升级到" :options="cutoffOptions" :note="now(current?.cutoff, cutoff)" />
        <div v-for="item in NUMBERS" :key="item.key" class="number">
          <label class="cell__body" :for="`${id}-${item.key}`">
            <span class="cell__title number__label">{{ item.label }}</span>
            <span v-if="item.help" class="cell__subtitle">{{ item.help }}</span>
            <span v-if="now(current?.[item.key], choice[item.key] ?? guide[item.key])" class="cell__subtitle">
              {{ now(current?.[item.key], choice[item.key] ?? guide[item.key]) }}
            </span>
          </label>
          <GuideNumberInput
            :id="`${id}-${item.key}`"
            :model-value="choice[item.key] ?? null"
            :guide="guide[item.key]"
            :min="item.min"
            :max="MAX_SCORE"
            @update:model-value="choice[item.key] = $event"
          />
        </div>
        <SelectField
          v-if="guide.language"
          :model-value="choice.language ?? null"
          label="语言"
          :options="languageOptions"
          :note="languageNote"
          @update:model-value="choice.language = $event"
        />
      </AppSection>
    </template>
  </div>
</template>

<style scoped>
.quality,
.number {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 56px;
  padding: 6px var(--cell-x);
}

.quality {
  padding-right: 4px;
}

.quality__rank {
  flex: none;
  min-width: 1.25em;
  color: var(--muted);
  text-align: center;
  font-variant-numeric: tabular-nums;
}

.quality__button {
  display: grid;
  flex: none;
  place-items: center;
  width: 44px;
  height: 44px;
  color: var(--link);
}

.quality__button + .quality__button {
  margin-left: -12px;
  color: var(--muted);
}

.quality__button:disabled {
  color: var(--muted);
  opacity: 0.4;
}

.number__label {
  font-size: 0.9375rem;
}

.empty {
  padding: 10px var(--cell-x);
  color: var(--muted);
  font-size: 0.8125rem;
}
</style>
