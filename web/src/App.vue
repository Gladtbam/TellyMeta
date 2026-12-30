<script setup lang="ts">
import { watch } from 'vue'
import { RouterView } from 'vue-router'
import logo from '@/assets/logo.svg'
import FeedbackHost from '@/components/FeedbackHost.vue'
import { overlayCount } from '@/lib/overlay'
import { isInTelegram } from '@/lib/telegram'

watch(overlayCount, (count) => document.body.classList.toggle('is-locked', count > 0))
</script>

<template>
  <div :inert="overlayCount > 0">
    <RouterView v-if="isInTelegram" />
    <main v-else class="page outside">
      <img class="outside__logo" :src="logo" alt="TellyMeta" width="88" height="88" />
      <h1 class="page__title">请在 Telegram 中打开</h1>
      <p class="page__lead">此页面需要 Telegram 的登录信息，请从机器人的菜单按钮或群内链接进入。</p>
    </main>
  </div>
  <FeedbackHost />
</template>

<style scoped>
.outside {
  padding-top: 20vh;
}

.outside__logo {
  display: block;
  /* 与标题文字左对齐 */
  margin: 0 16px 20px;
}
</style>
