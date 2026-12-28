<script setup lang="ts">
import { checkMediaName, MEDIA_NAME_RULE } from '@/lib/mediaName'
import TextField from './TextField.vue'

const model = defineModel<string>({ required: true })
</script>

<template>
  <TextField v-model="model" label="用户名" code :validate="checkMediaName" :note="MEDIA_NAME_RULE" />
</template>
