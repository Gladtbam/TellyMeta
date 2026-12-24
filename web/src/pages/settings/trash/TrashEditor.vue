<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed, reactive, ref } from 'vue'
import { call } from '@/api/client'
import type { TrashOptions, TrashSettings, TrashSync } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import SelectField from '@/components/SelectField.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { useForm } from '@/lib/form'
import { formatDateTime } from '@/lib/format'
import { SERVER_TYPE_LABELS } from '@/lib/server'
import { countCustom, groupsOf, isGroupOn, schemeLabel, sizeLabel } from '@/lib/trash'
import TrashPreviewSheet from './TrashPreviewSheet.vue'
import TrashProfileSheet from './TrashProfileSheet.vue'
import TrashSizeSheet from './TrashSizeSheet.vue'

const props = defineProps<{ serverId: number; sync: TrashSync; options: TrashOptions }>()
const emit = defineEmits<{ reload: [] }>()
const path = { server_id: props.serverId }
const serverLabel = SERVER_TYPE_LABELS[props.sync.server_type]

type Form = Required<TrashSettings>
const initial: Form = {
  profiles: [],
  quality_size: null,
  sizes: {},
  naming: {},
  custom_naming: {},
  ...props.sync.settings,
}
const state = reactive(
  useForm(initial, async (form) => {
    await call('put', '/api/settings/servers/{server_id}/trash', { path, body: form })
  }),
)

const REMOVED = '已从指南移除，请重新选择'

// --- 质量配置 ---

const choiceOf = (profileId: number) => state.form.profiles.find((item) => item.profile_id === profileId)
function describeProfile(profileId: number): string {
  const choice = choiceOf(profileId)
  if (!choice) return '不同步'
  const guide = props.options.profiles.find((item) => item.id === choice.guide_id)
  if (!guide) return REMOVED
  const groups = groupsOf(props.options, guide.id).filter((group) => isGroupOn(choice, group)).length
  const parts = [guide.name, `${groups} 个格式分组`]
  if (choice.sync_qualities === false) parts.push('只同步评分')
  const custom = countCustom(choice)
  if (custom) parts.push(`自定义 ${custom} 项`)
  return parts.join(' · ')
}
/** 已保存、但服务器上已不存在的质量配置。服务器离线时无法判断，不显示。 */
const missingProfiles = computed(() =>
  props.sync.server_error
    ? []
    : state.form.profiles.filter((item) => !props.sync.server_profiles.some((p) => p.id === item.profile_id)),
)
const removeProfile = (profileId: number) => {
  state.form.profiles = state.form.profiles.filter((item) => item.profile_id !== profileId)
}
const editing = ref<{ id: number; name: string } | null>(null)
const profileSheet = ref(false)
function editProfile(profile: { id: number; name: string }) {
  editing.value = profile
  profileSheet.value = true
}

// --- 文件大小与命名 ---

type Option = { value: string | null; label: string }
function withRemoved(options: Option[], selected: string | null | undefined): Option[] {
  const known = !selected || options.some((item) => item.value === selected)
  const list: Option[] = [{ value: null, label: '不同步' }, ...options]
  return known ? list : [...list, { value: selected, label: REMOVED }]
}
const sizeOptions = computed(() =>
  withRemoved(
    props.options.quality_sizes.map((item) => ({ value: item.id, label: sizeLabel(item.type) })),
    state.form.quality_size,
  ),
)
const size = computed(() => props.options.quality_sizes.find((item) => item.id === state.form.quality_size))
function setSize(id: string | null) {
  state.form.quality_size = id
  state.form.sizes = {} // 自定义数值是针对原来的选项调整的
}
const customSizes = computed(() => Object.keys(state.form.sizes).length)
const sizeSheet = ref(false)

const namingParts = computed(() =>
  props.options.naming.map((part) => {
    const selected = state.form.naming[part.key] ?? null
    return {
      ...part,
      selected,
      options: withRemoved(
        part.schemes.map((item) => ({ value: item.id, label: schemeLabel(item.id) })),
        selected,
      ),
      format: part.schemes.find((item) => item.id === selected)?.format,
      custom: state.form.custom_naming[part.key],
    }
  }),
)
function setNaming(key: string, scheme: string | null) {
  if (scheme === null) delete state.form.naming[key]
  else state.form.naming[key] = scheme
  delete state.form.custom_naming[key]
}

// --- 写入 ---

const previewSheet = ref(false)
const isEmpty = computed(
  () => !state.form.profiles.length && !state.form.quality_size && !Object.keys(state.form.naming).length,
)
async function saveAndPreview() {
  if ((await state.save()) && !isEmpty.value) previewSheet.value = true
}

const { busy, run } = useAction()
const restore = () =>
  run('restore', async () => {
    const confirmed = await confirmDialog({
      title: '恢复到同步前？',
      message: `同步修改过的格式、评分、画质、文件大小和命名会恢复原样，首次同步之后您自己对它们的修改也会被覆盖。新增的格式会留在 ${serverLabel} 中，但不再计分。上面的选择会保留，不想再同步请改为「不同步」。`,
      confirmText: '恢复',
      danger: true,
    })
    if (!confirmed) return
    const result = await call('post', '/api/settings/servers/{server_id}/trash/restore', { path })
    showResult(result.message, '已恢复')
    emit('reload')
  })
</script>

<template>
  <AppForm
    :dirty="state.dirty"
    :saving="state.saving"
    :save-label="isEmpty ? '保存' : '保存并查看改动'"
    @save="saveAndPreview"
    @reset="state.reset()"
  >
    <AppSection
      title="质量配置与评分"
      :footer="`决定优先下载哪个版本。会直接更新 ${serverLabel} 中的这个质量配置，正在使用它的影片之后可能会重新下载评分更高的版本。`"
    >
      <p v-if="sync.server_error" class="notice notice--warn" role="alert">
        <TriangleAlert :size="20" aria-hidden="true" />
        <span>无法读取质量配置：{{ sync.server_error }}</span>
      </p>
      <AppCell
        v-for="profile in sync.server_profiles"
        :key="profile.id"
        action
        :title="profile.name"
        :subtitle="describeProfile(profile.id)"
        @click="editProfile(profile)"
      />
      <AppCell
        v-for="item in missingProfiles"
        :key="`missing-${item.profile_id}`"
        title="已删除的质量配置"
        :subtitle="`${serverLabel} 中已找不到，不会再同步`"
      >
        <template #value>
          <button type="button" class="text-button" @click="removeProfile(item.profile_id)">移除</button>
        </template>
      </AppCell>
    </AppSection>

    <AppSection title="文件大小限制" :footer="`对整台 ${serverLabel} 生效，会覆盖您在 ${serverLabel} 中调整过的数值。需要不同的数值请在这里调整。`">
      <SelectField
        :model-value="state.form.quality_size"
        label="适用于"
        :options="sizeOptions"
        @update:model-value="setSize"
      />
      <AppCell
        v-if="size"
        action
        title="调整数值"
        :value="customSizes ? `已修改 ${customSizes} 项` : ''"
        @click="sizeSheet = true"
      />
    </AppSection>

    <AppSection title="文件命名规则" footer="只影响之后新导入的文件，已有文件不会改名。">
      <template v-for="part in namingParts" :key="part.key">
        <SelectField
          :model-value="part.selected"
          :label="part.label"
          :options="part.options"
          @update:model-value="setNaming(part.key, $event)"
        >
          <template v-if="part.format" #note>
            <span class="naming">{{ part.format }}</span>
            <button
              v-if="part.custom === undefined"
              type="button"
              class="text-button"
              :aria-label="`修改${part.label}的命名格式`"
              @click="state.form.custom_naming[part.key] = part.format"
            >
              修改格式
            </button>
          </template>
        </SelectField>
        <TextField
          v-if="part.custom !== undefined"
          v-model="state.form.custom_naming[part.key]!"
          :label="`${part.label}的自定义格式`"
          :rows="4"
          code
          required
        >
          <template #note>
            代替上面的方案，不会再被指南更新覆盖。
            <button type="button" class="text-button" @click="delete state.form.custom_naming[part.key]">
              改回指南的格式
            </button>
          </template>
        </TextField>
      </template>
    </AppSection>

    <AppSection v-if="!isEmpty || sync.can_restore" title="写入">
      <AppCell
        v-if="!isEmpty"
        action
        title="查看改动并写入"
        :subtitle="
          state.dirty
            ? '请先保存上面的修改'
            : sync.applied_at
              ? `上次写入：${formatDateTime(sync.applied_at)}`
              : '尚未写入'
        "
        :disabled="state.dirty"
        @click="previewSheet = true"
      />
      <AppCell
        v-if="sync.can_restore"
        action
        tone="danger"
        title="恢复到同步前"
        :busy="busy === 'restore'"
        @click="restore"
      />
    </AppSection>
  </AppForm>

  <TrashProfileSheet
    v-if="editing"
    v-model="profileSheet"
    v-model:choices="state.form.profiles"
    :profile="editing"
    :options="options"
    :server-label="serverLabel"
  />
  <TrashSizeSheet
    v-if="size"
    v-model="sizeSheet"
    v-model:sizes="state.form.sizes"
    :size="size"
    :server-type="sync.server_type"
  />
  <TrashPreviewSheet
    v-model="previewSheet"
    :server-id="serverId"
    :server-label="serverLabel"
    @changed="emit('reload')"
  />
</template>

<style scoped>
.naming {
  display: block;
  overflow-wrap: anywhere;
}
</style>
