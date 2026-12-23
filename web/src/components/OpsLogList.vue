<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { call, errorMessage } from '@/api/client'
import type { OpsAlertLog } from '@/api/types'
import type { Tone } from '@/lib/account'
import { formatDateTime } from '@/lib/format'
import { settings } from '@/stores/settings'
import AppSection from './AppSection.vue'
import SelectField from './SelectField.vue'
import StateView from './StateView.vue'
import StatusBadge from './StatusBadge.vue'

const PAGE_SIZE = 20
const SEVERITY: Record<string, { label: string; tone: Tone }> = {
  critical: { label: '严重', tone: 'danger' },
  warning: { label: '警告', tone: 'warn' },
  info: { label: '信息', tone: 'info' },
}
const DELIVERY: Record<string, string> = {
  sent: '已送达',
  partial: '部分送达',
  failed: '投递失败',
  suppressed_disabled: '通知已关闭，未投递',
  no_targets: '没有可用的投递目标',
}

const filter = reactive({ severity: '', server_id: null as number | null, event_type: '' })
const items = ref<OpsAlertLog[]>([])
const total = ref(0)
const loading = ref(false)
const error = ref('')
let latest = 0

if (!settings.servers.data.value) void settings.servers.load()
const serverOptions = computed(() => [
  { value: null, label: '全部服务器' },
  ...(settings.servers.data.value ?? []).map((server) => ({ value: server.id, label: server.name })),
])

async function load(append = false) {
  const current = ++latest
  loading.value = true
  if (!append) items.value = []
  try {
    const page = await call('get', '/api/settings/notifications/ops_logs', {
      query: {
        limit: PAGE_SIZE,
        offset: items.value.length,
        severity: filter.severity || undefined,
        server_id: filter.server_id ?? undefined,
        event_type: filter.event_type.trim() || undefined,
      },
    })
    if (current !== latest) return
    items.value.push(...page.items)
    total.value = page.total
    error.value = ''
  } catch (e) {
    if (current === latest) error.value = errorMessage(e)
  } finally {
    if (current === latest) loading.value = false
  }
}
void load()

const deliveryText = (log: OpsAlertLog) =>
  log.delivered_targets?.length
    ? `已投递 ${log.delivered_targets.length} 个目标`
    : (DELIVERY[log.delivery_status] ?? log.delivery_status)
</script>

<template>
  <AppSection title="筛选">
    <SelectField
      v-model="filter.severity"
      label="级别"
      :options="[
        { value: '', label: '全部级别' },
        { value: 'critical', label: '严重' },
        { value: 'warning', label: '警告' },
        { value: 'info', label: '信息' },
      ]"
      @update:model-value="load()"
    />
    <SelectField v-model="filter.server_id" label="服务器" :options="serverOptions" @update:model-value="load()" />
    <form class="event" @submit.prevent="load()">
      <label class="sr-only" for="ops-event">事件类型</label>
      <input id="ops-event" v-model="filter.event_type" class="input" placeholder="事件类型，例如 server_offline" autocapitalize="off" />
      <button type="submit" class="button button--plain" :disabled="loading">查询</button>
    </form>
  </AppSection>

  <AppSection :title="loading && !items.length ? '告警记录' : `告警记录 · 共 ${total} 条`">
    <StateView
      v-if="!items.length"
      :loading="loading"
      :error="error"
      empty="近 30 天没有符合条件的告警"
      @retry="load()"
    />
    <article v-for="log in items" :key="log.id" class="log">
      <header class="log__head">
        <h3 class="log__title">{{ log.title }}</h3>
        <StatusBadge :tone="SEVERITY[log.severity]?.tone ?? 'neutral'">
          {{ SEVERITY[log.severity]?.label ?? log.severity }}
        </StatusBadge>
      </header>
      <p class="log__body prewrap">{{ log.body_text }}</p>
      <p class="log__meta">
        {{ [formatDateTime(log.created_at), log.server_name, deliveryText(log)].filter(Boolean).join(' · ') }}
      </p>
      <p v-if="log.error_message" class="log__error">投递错误：{{ log.error_message }}</p>
    </article>
    <div v-if="items.length && items.length < total" class="more">
      <p v-if="error" class="log__error">{{ error }}</p>
      <button type="button" class="button button--plain button--block" :disabled="loading" @click="load(true)">
        {{ loading ? '正在加载…' : '加载更多' }}
      </button>
    </div>
  </AppSection>
</template>

<style scoped>
.event {
  display: flex;
  gap: 8px;
  padding: 10px var(--cell-x) 12px;
}

.event .button {
  flex: none;
  min-height: 44px;
}

.log,
.more {
  padding: 12px var(--cell-x);
}

.log__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.log__title {
  font-weight: 600;
}

.log__body {
  margin-top: 6px;
  font-size: 0.9375rem;
}

.log__meta {
  margin-top: 6px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.log__error {
  margin-top: 4px;
  color: var(--danger);
  font-size: 0.8125rem;
}
</style>
