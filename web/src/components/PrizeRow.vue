<script setup lang="ts">
import { RouterLink } from 'vue-router'
import type { PrizeStatus } from '@/api/types'
import StatusBadge from '@/components/StatusBadge.vue'
import { confirmDialog } from '@/lib/feedback'
import { PRIZE_STATUS } from '@/lib/giveaways'

/** 某人获得的一份奖品；需要管理员处理时显示操作按钮。 */
const props = defineProps<{
  name: string
  label: string
  detail?: string
  status?: PrizeStatus | null
  isMe?: boolean
  /** 传入后显示查看该用户的入口。 */
  userId?: number
  disabled?: boolean
}>()
const emit = defineEmits<{ handle: [action: 'retry' | 'delivered'] }>()

async function handle(action: 'retry' | 'delivered') {
  const isRetry = action === 'retry'
  const isConfirmed = await confirmDialog({
    title: isRetry ? '重新发放这份奖品？' : '标记为已发放？',
    message: isRetry
      ? `会再次给 ${props.name} 发放「${props.label}」。请先确认对方还没有收到。`
      : `表示您已经把「${props.label}」交给 ${props.name}，程序不会再发放。`,
    confirmText: isRetry ? '重新发放' : '已发放',
  })
  if (isConfirmed) emit('handle', action)
}
</script>

<template>
  <div class="prize">
    <div class="prize__head">
      <span class="prize__name">{{ name }}<strong v-if="isMe">（我）</strong></span>
      <StatusBadge v-if="status" :tone="PRIZE_STATUS[status].tone">{{ PRIZE_STATUS[status].label }}</StatusBadge>
    </div>
    <p class="prize__text">{{ label }}</p>
    <p v-if="detail" class="prize__text">{{ detail }}</p>
    <div v-if="status === 'manual' || status === 'failed'" class="prize__actions">
      <button
        v-if="status === 'failed'"
        type="button"
        class="text-button"
        :disabled="disabled"
        @click="handle('retry')"
      >
        重新发放
      </button>
      <button type="button" class="text-button" :disabled="disabled" @click="handle('delivered')">
        标记为已发放
      </button>
      <RouterLink v-if="userId" class="text-button" :to="`/user/${userId}`">查看用户</RouterLink>
    </div>
  </div>
</template>

<style scoped>
.prize {
  padding: 12px var(--cell-x);
}

.prize__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.prize__name {
  min-width: 0;
  overflow-wrap: anywhere;
}

.prize__text {
  margin-top: 2px;
  color: var(--muted);
  font-size: 0.875rem;
}

.prize__actions {
  display: flex;
  gap: 20px;
}

.prize__actions a {
  display: flex;
  align-items: center;
}
</style>
