<script setup lang="ts">
import { watch } from 'vue'
import { call } from '@/api/client'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import StateView from '@/components/StateView.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { createResource } from '@/lib/resource'

const props = defineProps<{ serverId: number }>()
const open = defineModel<boolean>({ required: true })

const { data, error, loading, load } = createResource(() =>
  call('get', '/api/settings/servers/{server_id}/nsfw_libraries', { path: { server_id: props.serverId } }),
)
watch(open, (isOpen) => {
  if (isOpen) void load()
})

async function toggle(libraryId: string, next: boolean) {
  await call('post', '/api/settings/servers/{server_id}/nsfw_libraries/{lib_id}', {
    path: { server_id: props.serverId, lib_id: libraryId },
    body: { is_nsfw: next },
  })
  const library = data.value?.find((item) => item.id === libraryId)
  if (library) library.is_nsfw = next
}
</script>

<template>
  <BottomSheet v-model="open" title="NSFW 媒体库">
    <AppSection footer="选中的媒体库默认对用户隐藏，用户开启 NSFW 后才能看到。修改会立即保存。">
      <StateView v-if="!data?.length" :loading="loading" :error="error" empty="没有读取到媒体库" @retry="load" />
      <SwitchCell
        v-for="library in data"
        :key="library.id"
        :model-value="library.is_nsfw"
        :title="library.name"
        :save="(next) => toggle(library.id, next)"
      />
    </AppSection>
  </BottomSheet>
</template>
