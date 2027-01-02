<script setup lang="ts">
import type { GameRound } from '@/api/types'
import AppCell from './AppCell.vue'
import AppSection from './AppSection.vue'
import StateView from './StateView.vue'

defineProps<{ round: GameRound; empty: string }>()
</script>

<template>
  <AppSection :title="round.status === 'active' ? '获奖名单 · 进行中' : '获奖名单 · 已结束'">
    <StateView v-if="!round.winners?.length" :empty="empty" />
    <AppCell
      v-for="winner in round.winners"
      :key="winner.rank"
      :title="`${winner.rank}. ${winner.user_name}`"
      :subtitle="winner.elapsed_seconds != null ? `用时 ${winner.elapsed_seconds} 秒` : undefined"
      :value="winner.reward_summary"
    />
  </AppSection>
</template>
