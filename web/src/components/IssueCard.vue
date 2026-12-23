<script setup lang="ts">
import type { AdminMediaIssue, MediaIssue } from '@/api/types'
import { formatDateTime } from '@/lib/format'
import { ISSUE_KINDS, ISSUE_STATUS } from '@/lib/issues'
import StatusBadge from './StatusBadge.vue'

defineProps<{ issue: MediaIssue | AdminMediaIssue }>()
</script>

<template>
  <article class="issue">
    <header class="issue__head">
      <h3 class="issue__title">{{ issue.title }}</h3>
      <StatusBadge :tone="ISSUE_STATUS[issue.status].tone">{{ ISSUE_STATUS[issue.status].label }}</StatusBadge>
    </header>
    <p class="issue__meta">
      {{ ISSUE_KINDS[issue.kind] }} · {{ issue.server_name }} · {{ formatDateTime(issue.created_at) }}
    </p>
    <slot />
    <p v-if="issue.detail" class="issue__text prewrap">{{ issue.detail }}</p>
    <p v-if="issue.reply" class="issue__text prewrap"><b>管理员回复：</b>{{ issue.reply }}</p>
    <slot name="actions" />
  </article>
</template>

<style scoped>
.issue {
  padding: 12px var(--cell-x);
}

.issue__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.issue__title {
  font-weight: 600;
}

.issue__meta {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.issue__text {
  margin-top: 6px;
  font-size: 0.875rem;
}
</style>
