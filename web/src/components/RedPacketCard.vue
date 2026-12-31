<script setup lang="ts">
import { computed, ref } from 'vue'
import type { RedPacket } from '@/api/types'
import { formatShortDateTime } from '@/lib/format'
import { RED_PACKET_STATUS } from '@/lib/giveaways'
import { openLink } from '@/lib/telegram'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{ packet: RedPacket; busy: boolean }>()
defineEmits<{ close: [] }>()

const status = computed(() => RED_PACKET_STATUS[props.packet.status])
const mine = computed(() => props.packet.claims.find((claim) => claim.is_me))
const expanded = ref(false)
</script>

<template>
  <article class="packet">
    <header class="packet__head">
      <h3 class="packet__title">{{ packet.note }}</h3>
      <StatusBadge :tone="status.tone">{{ status.label }}</StatusBadge>
    </header>
    <p class="packet__meta">
      {{ packet.sender_name }}{{ packet.is_system ? '（系统红包）' : '' }} ·
      {{ formatShortDateTime(packet.created_at) }}
      <template v-if="packet.audience === 'media'"><br />仅限有可用媒体账号的成员</template>
    </p>
    <p class="packet__text">
      {{ packet.total_points }} 积分，已抢 {{ packet.claimed_count }}/{{ packet.shares }} 个<template v-if="mine"
        >，<strong>我抢到 {{ mine.points }} 积分</strong></template
      >
    </p>
    <ul v-if="expanded" class="packet__claims">
      <li v-for="(claim, index) in packet.claims" :key="index">
        <span>{{ claim.name }}</span>
        <span>{{ claim.points }} 积分</span>
      </li>
    </ul>
    <div class="packet__actions">
      <button
        v-if="packet.status === 'active' && packet.message_url"
        type="button"
        class="text-button"
        @click="openLink(packet.message_url)"
      >
        {{ mine ? '在群里查看' : '去群里抢' }}
      </button>
      <button v-if="packet.claims.length" type="button" class="text-button" @click="expanded = !expanded">
        {{ expanded ? '收起' : '领取记录' }}
      </button>
      <button v-if="packet.can_close" type="button" class="text-button" :disabled="busy" @click="$emit('close')">
        提前结束
      </button>
    </div>
  </article>
</template>

<style scoped>
.packet {
  padding: 12px var(--cell-x);
}

.packet__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.packet__title {
  min-width: 0;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.packet__meta {
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.8125rem;
}

.packet__text {
  margin-top: 6px;
  font-size: 0.875rem;
  font-variant-numeric: tabular-nums;
}

.packet__claims {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 6px;
  margin: 8px 0 0;
  padding: 0;
  font-size: 0.875rem;
  list-style: none;
}

.packet__claims li {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  font-variant-numeric: tabular-nums;
}

.packet__claims span:first-child {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.packet__claims span:last-child {
  flex: none;
}

.packet__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0 20px;
}
</style>
