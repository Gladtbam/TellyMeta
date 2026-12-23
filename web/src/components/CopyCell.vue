<script setup lang="ts">
import { Copy } from '@lucide/vue'
import { copyText } from '@/lib/feedback'

const props = defineProps<{ title: string; value: string; note?: string; notice?: string }>()
</script>

<template>
  <button type="button" class="cell" @click="copyText(props.value, props.notice)">
    <span class="cell__body">
      <span class="cell__title">{{ value }}</span>
      <span class="cell__subtitle">{{ title }}<template v-if="note"> · {{ note }}</template></span>
    </span>
    <Copy class="cell__chevron" :size="18" aria-label="复制" />
  </button>
</template>
