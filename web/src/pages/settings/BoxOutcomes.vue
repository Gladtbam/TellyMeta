<script setup lang="ts">
import { computed } from 'vue'
import type { BoxReturns } from '@/lib/boxReturns'

/** 打开一次盲盒赚、回本和亏的概率。 */
const props = defineProps<{ returns: BoxReturns }>()

const outcomes = computed(() =>
  [
    { id: 'win', label: '赚', percent: props.returns.win },
    { id: 'even', label: '回本', percent: props.returns.even },
    { id: 'lose', label: '亏', percent: props.returns.lose },
    { id: 'unpriced', label: '无法换算', percent: props.returns.unpriced },
  ].filter(({ id, percent }) => id !== 'unpriced' || percent > 0),
)
</script>

<template>
  <div class="outcomes">
    <div class="outcomes__bar" aria-hidden="true">
      <span
        v-for="{ id, percent } in outcomes.filter((item) => item.percent > 0)"
        :key="id"
        :class="`is-${id}`"
        :style="{ flexGrow: percent }"
      />
    </div>
    <dl class="outcomes__list">
      <div v-for="{ id, label, percent } in outcomes" :key="id">
        <dt><i :class="`is-${id}`" aria-hidden="true" />{{ label }}</dt>
        <dd>{{ percent }}%</dd>
      </div>
    </dl>
  </div>
</template>

<style scoped>
.outcomes {
  padding: 14px var(--cell-x);
}

.outcomes__bar {
  display: flex;
  gap: 2px;
  height: 10px;
  overflow: hidden;
  border-radius: 4px;
}

.outcomes__bar > span {
  flex: 1 1 0;
  min-width: 2px;
}

.outcomes__list {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px 6px;
  margin: 12px 0 0;
}

.outcomes__list dt {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.outcomes__list i {
  width: 8px;
  height: 8px;
  border-radius: 2px;
}

.outcomes__list dd {
  margin: 2px 0 0;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.is-win {
  background: var(--ok);
}

.is-even {
  background: var(--muted);
}

.is-lose {
  background: var(--danger);
}

.is-unpriced {
  background: var(--fill-strong);
}
</style>
