<script setup lang="ts">
import { CloudOff, LoaderCircle } from '@lucide/vue'

defineProps<{
  loading?: boolean
  error?: string
  empty?: string
}>()
defineEmits<{ retry: [] }>()
</script>

<template>
  <div v-if="error" class="state" role="alert">
    <CloudOff :size="32" :stroke-width="1.5" aria-hidden="true" />
    <p>{{ error }}</p>
    <button type="button" class="button button--plain button--small" @click="$emit('retry')">重新加载</button>
  </div>
  <div v-else-if="loading" class="state" role="status">
    <LoaderCircle class="spin" :size="26" aria-hidden="true" />
    <span class="sr-only">正在加载</span>
  </div>
  <div v-else class="state"><slot>{{ empty }}</slot></div>
</template>

<style scoped>
.state {
  display: grid;
  gap: 12px;
  justify-items: center;
  padding: 32px 24px;
  color: var(--muted);
  font-size: 0.9375rem;
  text-align: center;
}
</style>
