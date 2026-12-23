<script setup lang="ts">
defineProps<{ title?: string; footer?: string }>()
</script>

<template>
  <section class="section">
    <header v-if="title || $slots.action" class="section__head">
      <h2 class="section__title">{{ title }}</h2>
      <slot name="action" />
    </header>
    <div class="section__card"><slot /></div>
    <p v-if="footer || $slots.footer" class="section__foot">
      <slot name="footer">{{ footer }}</slot>
    </p>
  </section>
</template>
