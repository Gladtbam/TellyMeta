<script setup lang="ts">
import { onScopeDispose, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import RadioChips from '@/components/RadioChips.vue'
import SearchBox from '@/components/SearchBox.vue'
import ServerLogo from '@/components/ServerLogo.vue'
import StateView from '@/components/StateView.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { ACCOUNT_STATES, type AccountState } from '@/lib/account'
import { useAction } from '@/lib/action'
import { createResource } from '@/lib/resource'

const route = useRoute()
const router = useRouter()

type StateFilter = AccountState | 'all'
const STATE_OPTIONS = [
  { value: 'all' as StateFilter, label: '全部' },
  ...Object.entries(ACCOUNT_STATES).map(([value, { label }]) => ({ value: value as AccountState, label })),
]
const isState = (value: unknown): value is AccountState => typeof value === 'string' && value in ACCOUNT_STATES

// 条件保存在地址中，从用户卡片返回时仍是原来的结果
const query = ref(typeof route.query.q === 'string' ? route.query.q : '')
const state = ref<StateFilter>(isState(route.query.state) ? route.query.state : 'all')

const fetchPage = (offset = 0) =>
  call('get', '/api/miniapp/admin/users', {
    query: {
      query: query.value.trim(),
      state: state.value === 'all' ? undefined : state.value,
      offset,
    },
  })

const hasMore = ref(false)
const { data: users, error, loading, load } = createResource(async () => {
  const page = await fetchPage()
  hasMore.value = page.has_more
  return page.items
})
void load()

let timer = 0
function search(delay = 0) {
  window.clearTimeout(timer)
  timer = window.setTimeout(() => {
    void router.replace({
      query: {
        q: query.value.trim() || undefined,
        state: state.value === 'all' ? undefined : state.value,
      },
    })
    users.value = null
    void load()
  }, delay)
}
watch(query, () => search(500))
watch(state, () => search())
onScopeDispose(() => window.clearTimeout(timer))

const { busy, run } = useAction()
const loadMore = () =>
  run('more', async () => {
    const current = users.value
    if (!current) return
    const page = await fetchPage(current.length)
    // 加载期间已更换条件时丢弃结果
    if (users.value !== current) return
    current.push(...page.items)
    hasMore.value = page.has_more
  })
</script>

<template>
  <main class="page">
    <h1 class="page__title">查找用户</h1>
    <SearchBox v-model="query" label="昵称、@用户名、ID 或媒体账号" @search="search()" />
    <RadioChips v-model="state" label="账号状态" :options="STATE_OPTIONS" />

    <AppSection :footer="query.trim() ? undefined : '默认列出有媒体账号的用户，最早到期的在前。'">
      <StateView
        v-if="!users?.length"
        :loading="loading"
        :error="error"
        :empty="query.trim() ? '没有找到符合条件的用户' : '没有符合条件的媒体账号'"
        @retry="load"
      />
      <AppCell v-for="user in users" :key="user.user_id" :to="`/user/${user.user_id}`" :title="user.name">
        <template #subtitle>
          ID {{ user.user_id }}
          <span v-if="!user.accounts.length" class="account">没有媒体账号</span>
          <span v-for="account in user.accounts" :key="account.server_id" class="account">
            <ServerLogo :type="account.server_type" :size="16" />
            <span class="account__name">{{ account.media_name }} · {{ account.server_name }}</span>
            <StatusBadge :tone="ACCOUNT_STATES[account.state].tone">
              {{ ACCOUNT_STATES[account.state].label }}
            </StatusBadge>
          </span>
        </template>
      </AppCell>
      <AppCell v-if="hasMore" action tone="accent" title="加载更多" :busy="busy !== null" @click="loadMore" />
    </AppSection>
  </main>
</template>

<style scoped>
.account {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
}

.account__name {
  min-width: 0;
  overflow-wrap: anywhere;
}
</style>
