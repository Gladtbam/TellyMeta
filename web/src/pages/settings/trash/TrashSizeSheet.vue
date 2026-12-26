<script setup lang="ts">
import { ref, watch } from 'vue'
import type { TrashQualitySize, TrashServerState, TrashSizeLimit } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import NumberField from '@/components/NumberField.vue'
import { findInvalidControl } from '@/lib/form'
import { sizeText } from '@/lib/trash'

type Field = keyof TrashSizeLimit
const FIELDS: { key: Field; label: string }[] = [
  { key: 'min', label: '最小' },
  { key: 'preferred', label: '首选' },
  { key: 'max', label: '最大' },
]

const props = defineProps<{
  size: TrashQualitySize
  serverType: 'radarr' | 'sonarr'
  /** 服务器的当前数值。 */
  current: NonNullable<TrashServerState['sizes']>
  serverLabel: string
}>()
const open = defineModel<boolean>({ required: true })
const sizes = defineModel<Record<string, TrashSizeLimit>>('sizes', { required: true })

const expanded = ref('')
watch(open, () => (expanded.value = ''))

type Limit = TrashQualitySize['qualities'][number]
/** 首选没有自定义时，跟着自定义的上下限收进范围内，与服务端的合并方式一致。 */
function merge(limit: Limit): Record<Field, number> {
  const custom = sizes.value[limit.quality]
  const min = custom?.min ?? limit.min
  const max = custom?.max ?? limit.max
  return { min, max, preferred: custom?.preferred ?? Math.max(min, Math.min(limit.preferred, max)) }
}
const show = (value: (key: Field) => string) => FIELDS.map(({ key, label }) => `${label} ${value(key)}`).join(' · ')
/** 列出写入后的数值；与服务器不同时，先列出现在的数值。 */
function describe(limit: Limit): string {
  const merged = merge(limit)
  const after = show((key) => sizeText(props.serverType, key, merged[key]))
  const now = props.current[limit.quality]
  if (!now) return after
  const before = show((key) => sizeText(props.serverType, key, now[key] ?? Infinity))
  return before === after ? `${after}\n与 ${props.serverLabel} 一致` : `现在 ${before}\n写入后 ${after}`
}
/** 输入框为空时实际使用的数值。 */
const fallback = (limit: Limit, key: Field) =>
  sizeText(props.serverType, key, key === 'preferred' ? merge(limit).preferred : limit[key])
function setValue(quality: string, key: Field, value: number | null) {
  const next = { ...sizes.value[quality], [key]: value }
  if (FIELDS.every((field) => next[field.key] == null)) delete sizes.value[quality]
  else sizes.value[quality] = next
}

const root = ref<HTMLElement | null>(null)
function finish() {
  const invalid = root.value && findInvalidControl(root.value)
  if (invalid) invalid.focus()
  else open.value = false
}
</script>

<template>
  <BottomSheet v-model="open" title="调整文件大小">
    <div ref="root">
      <AppSection
        footer="单位为 MB/分钟。灰色为指南的数值，留空则跟随指南；首选和最大填 2000 或更大表示不限。改过的数值不会再被指南更新覆盖。"
      >
        <template v-for="limit in size.qualities" :key="limit.quality">
          <AppCell
            class="limit"
            action
            :aria-expanded="expanded === limit.quality"
            :title="limit.quality"
            :subtitle="describe(limit)"
            :value="sizes[limit.quality] ? '自己改过' : ''"
            @click="expanded = expanded === limit.quality ? '' : limit.quality"
          />
          <template v-if="expanded === limit.quality">
            <NumberField
              v-for="field in FIELDS"
              :key="field.key"
              class="value"
              :model-value="sizes[limit.quality]?.[field.key] ?? null"
              :label="field.label"
              optional
              :min="0"
              :max="100000"
              step="any"
              :placeholder="fallback(limit, field.key)"
              @update:model-value="setValue(limit.quality, field.key, $event)"
            />
          </template>
        </template>
      </AppSection>
    </div>
    <template #footer>
      <button type="button" class="button" @click="finish">完成</button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.limit :deep(.cell__subtitle) {
  white-space: pre-line;
}

.value {
  padding-left: calc(var(--cell-x) * 2);
}
</style>
