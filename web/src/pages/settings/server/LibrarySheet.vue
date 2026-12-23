<script setup lang="ts">
import { ChevronLeft } from '@lucide/vue'
import { computed, ref, watch } from 'vue'
import { call } from '@/api/client'
import type { ArrResources, Library } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import SelectField from '@/components/SelectField.vue'
import StateView from '@/components/StateView.vue'
import { useAction } from '@/lib/action'
import { showResult } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { SERVER_TYPE_LABELS } from '@/lib/server'

const props = defineProps<{ serverId: number }>()
const open = defineModel<boolean>({ required: true })

const libraries = createResource(() =>
  call('get', '/api/settings/servers/{server_id}/libraries', { path: { server_id: props.serverId } }),
)
const managers = createResource(() => call('get', '/api/settings/bindings/options'))

/** 正在编辑的媒体库；为空时显示列表。 */
const current = ref<Library | null>(null)
const managerId = ref<number | null>(null)
const profileId = ref<number | null>(null)
const folder = ref<string | null>(null)

const resources = createResource(async () => {
  if (managerId.value === null) return null
  const result = (await call('get', '/api/settings/arr/{server_id}/resources', {
    path: { server_id: managerId.value },
  })) as unknown as ArrResources
  // 保留仍然有效的选择，否则选中第一项
  const { profiles, folders } = result
  if (!profiles.some((item) => item.id === profileId.value)) profileId.value = profiles[0]?.id ?? null
  if (!folders.some((item) => item.path === folder.value)) folder.value = folders[0]?.path ?? null
  return result
})

watch(open, (isOpen) => {
  if (!isOpen) return
  current.value = null
  void libraries.load()
  void managers.load()
})
watch(managerId, () => {
  resources.data.value = null
  void resources.load()
})

function edit(library: Library) {
  current.value = library
  profileId.value = library.binding?.quality_profile_id ?? null
  folder.value = library.binding?.root_folder ?? null
  managerId.value = library.binding?.arr_id ?? null
}

const managerOptions = computed(() => [
  { value: null, label: '不使用' },
  ...(managers.data.value ?? []).map((item) => ({
    value: item.id,
    label: `${item.name}（${SERVER_TYPE_LABELS[item.type] ?? item.type}）`,
  })),
])
const profileOptions = computed(() =>
  (resources.data.value?.profiles ?? []).map((item) => ({ value: item.id, label: item.name })),
)
const folderOptions = computed(() =>
  (resources.data.value?.folders ?? []).map((item) => ({ value: item.path, label: item.path })),
)
const canSave = computed(
  () => managerId.value === null || (profileId.value !== null && folder.value !== null && resources.data.value),
)

const { busy, run } = useAction()
const save = () =>
  run('save', async () => {
    if (!current.value) return
    const path = { server_id: props.serverId, library_name: current.value.name }
    if (managerId.value === null) {
      if (current.value.binding) {
        await call('delete', '/api/settings/servers/{server_id}/bindings/{library_name}', { path })
      }
    } else {
      await call('post', '/api/settings/servers/{server_id}/bindings/{library_name}', {
        path,
        body: {
          arr_id: managerId.value,
          quality_profile_id: profileId.value as number,
          root_folder: folder.value as string,
        },
      })
    }
    current.value = null
    void libraries.load()
    showResult(null, '已保存')
  })
</script>

<template>
  <BottomSheet v-model="open" :title="current?.name ?? '求片媒体库'">
    <template v-if="current">
      <AppSection footer="用户在这个媒体库求片并通过审核后，会添加到选定的服务器。">
        <SelectField v-model="managerId" label="添加到" :options="managerOptions" stacked />
        <template v-if="managerId !== null">
          <StateView
            v-if="!resources.data.value"
            :loading="resources.loading.value"
            :error="resources.error.value"
            @retry="resources.load"
          />
          <template v-else>
            <SelectField v-model="profileId" label="质量配置" :options="profileOptions" stacked />
            <SelectField v-model="folder" label="保存位置" :options="folderOptions" stacked />
          </template>
        </template>
      </AppSection>
      <button type="button" class="text-button back" @click="current = null">
        <ChevronLeft :size="18" aria-hidden="true" />返回媒体库列表
      </button>
    </template>
    <AppSection v-else footer="没有选择服务器的媒体库不能求片。">
      <StateView
        v-if="!libraries.data.value?.length"
        :loading="libraries.loading.value"
        :error="libraries.error.value"
        empty="没有读取到媒体库"
        @retry="libraries.load"
      />
      <AppCell
        v-for="library in libraries.data.value"
        :key="library.name"
        action
        :title="library.name"
        :value="library.binding?.arr_name ?? '未设置'"
        @click="edit(library)"
      />
    </AppSection>

    <template v-if="current" #footer>
      <button type="button" class="button" :disabled="!canSave || busy !== null" @click="save">
        {{ busy ? '正在保存…' : '保存' }}
      </button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.back {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0 12px;
}
</style>
