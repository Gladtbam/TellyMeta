<script setup lang="ts">
import { RouterView } from 'vue-router'
import StateView from '@/components/StateView.vue'
import { settings } from '@/stores/settings'

const { data, error, loading, load } = settings.system
void load()
void settings.servers.load()
</script>

<template>
  <main class="page">
    <h1 class="page__title">{{ $route.meta.title }}</h1>
    <!-- 按路径重建页面：添加服务器后会跳到同一组件的编辑页，需要重新加载 -->
    <RouterView v-if="data" :key="$route.path" />
    <StateView v-else :loading="loading" :error="error" @retry="load" />
  </main>
</template>
