<script setup lang="ts">
import { Search } from '@lucide/vue'

defineProps<{ label: string }>()
defineEmits<{ search: [] }>()
const model = defineModel<string>({ required: true })
</script>

<template>
  <form class="search" role="search" @submit.prevent="$emit('search')">
    <Search class="search__icon" :size="20" aria-hidden="true" />
    <input
      v-model="model"
      class="input search__input"
      type="search"
      :placeholder="label"
      :aria-label="label"
      autocomplete="off"
      autocapitalize="off"
      enterkeyhint="search"
    />
  </form>
</template>

<style scoped>
.search {
  position: relative;
  margin-top: 16px;
}

.search__icon {
  position: absolute;
  top: 13px;
  left: 14px;
  color: var(--muted);
  pointer-events: none;
}

.search__input {
  min-height: 46px;
  padding-left: 44px;
  background: var(--surface);
}
</style>
