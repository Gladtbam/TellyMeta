<script setup lang="ts">
import { computed } from 'vue'
import GuideNumberInput from '@/components/GuideNumberInput.vue'
import { type FormatScore, isScoreChanged, MAX_SCORE } from '@/lib/trash'

const props = defineProps<{
  name: string
  guide: number
  /** 推荐配置必定包含、不能取消。 */
  fixed?: boolean
  /** 所在分组没有启用。 */
  disabled?: boolean
  /** 同时选中的互斥格式名称。 */
  conflict?: string
  /** 无法连接服务器时为空，不显示对照。 */
  score?: FormatScore
  serverLabel: string
}>()
const on = defineModel<boolean>('on', { required: true })
const custom = defineModel<number | null>('custom', { required: true })

const status = computed(() => {
  if (!props.score) return ''
  const { current, after } = props.score
  if (isScoreChanged(props.score)) {
    return current === null ? '将新增' : `现在 ${current} → 写入后 ${after}`
  }
  if (on.value) return current === null ? '将新增，不计分' : '已一致'
  return current ? `${props.serverLabel} 现为 ${current}，不会改动` : ''
})
</script>

<template>
  <div class="format" :class="{ 'is-off': !on }">
    <label class="format__main">
      <input v-model="on" class="format__check" type="checkbox" :disabled="fixed || disabled" />
      <span class="format__text">
        <span class="format__name">{{ name }}</span>
        <span v-if="status" class="format__status" :class="{ 'is-changed': score && isScoreChanged(score) }">
          {{ status }}
        </span>
        <span v-if="on && conflict" class="format__status is-conflict" role="alert">不能与「{{ conflict }}」同时选</span>
        <span v-if="on && custom !== null" class="format__status">指南为 {{ guide }}，清空可改回</span>
      </span>
    </label>
    <GuideNumberInput
      v-if="on"
      v-model="custom"
      :guide="guide"
      :min="-MAX_SCORE"
      :max="MAX_SCORE"
      :aria-label="`${name} 的分数`"
    />
    <span v-else class="format__guide">{{ guide }}</span>
  </div>
</template>

<style scoped>
.format {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 56px;
  padding: 6px var(--cell-x);
}

.format__main {
  display: flex;
  flex: 1;
  align-items: center;
  gap: 12px;
  min-width: 0;
  min-height: 44px;
  cursor: pointer;
}

.format__check {
  flex: none;
  width: 20px;
  height: 20px;
  margin: 0;
  accent-color: var(--accent);
}

.format__text {
  min-width: 0;
}

.format__name,
.format__status {
  display: block;
  overflow-wrap: anywhere;
}

.format__name {
  font-size: 0.9375rem;
}

.format__status {
  color: var(--muted);
  font-size: 0.8125rem;
  font-variant-numeric: tabular-nums;
}

.format__status.is-changed {
  color: var(--text);
}

.format__status.is-conflict {
  color: var(--danger);
}

.format__guide {
  flex: none;
  padding-right: 10px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.is-off .format__name {
  color: var(--muted);
}
</style>
