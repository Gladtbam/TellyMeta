<script setup lang="ts">
defineProps<{ stats: { label: string; value: string | number; unit?: string }[] }>()
</script>

<template>
  <dl class="stats">
    <div v-for="stat in stats" :key="stat.label" class="stats__item">
      <dt>{{ stat.label }}</dt>
      <dd>
        {{ stat.value }}<small v-if="stat.unit">{{ stat.unit }}</small>
      </dd>
    </div>
  </dl>
</template>

<style scoped>
.stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 14px 8px;
  margin: 0;
  padding: 14px var(--cell-x);
}

.stats__item {
  display: flex;
  flex-direction: column;
}

.stats dt {
  color: var(--muted);
  font-size: 0.8125rem;
}

.stats dd {
  margin: 2px 0 0;
  font-size: 1.375rem;
  font-weight: 650;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}

.stats small {
  margin-left: 2px;
  color: var(--muted);
  font-size: 0.8125rem;
  font-weight: 400;
}
</style>
