<script setup lang="ts">
import { CircleCheck, CircleDashed, Info, PencilLine, RefreshCw, TriangleAlert } from '@lucide/vue'
import { computed, reactive, ref } from 'vue'
import { call } from '@/api/client'
import type { TrashOptions, TrashSettings, TrashSync } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import SelectField from '@/components/SelectField.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import TextField from '@/components/TextField.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showResult } from '@/lib/feedback'
import { useForm } from '@/lib/form'
import { formatDateTime } from '@/lib/format'
import { createResource } from '@/lib/resource'
import { SERVER_TYPE_LABELS } from '@/lib/server'
import { countActions, countCustom, isPicked, schemeLabel, selectedFormatIds, sizeLabel } from '@/lib/trash'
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

defineExpose({ isDirty: computed(() => state.dirty) })

const REMOVED = '已从指南移除，请重新选择'

// --- 质量配置 ---

const profiles = computed(() => props.sync.server.profiles ?? [])
const choiceOf = (profileId: number) => state.form.profiles.find((item) => item.profile_id === profileId)
function describeProfile(profileId: number): string {
  const choice = choiceOf(profileId)
  if (!choice) return '不同步'
  const guide = props.options.profiles.find((item) => item.id === choice.guide_id) ?? null
  const picked = isPicked(choice)
  if (!guide && !picked) return REMOVED
  const count = selectedFormatIds(props.options, guide, choice).length
  const parts = [guide ? `同步自 ${guide.name}` : '自己挑格式', count ? `${count} 个格式` : '还没有勾选格式']
  if (guide && choice.sync_qualities === false) parts.push('只同步分数')
  const custom = countCustom(choice)
  if (custom) parts.push(`自己改过 ${custom} 项`)
  return parts.join(' · ')
}
/** 已保存、但服务器上已不存在的质量配置。服务器离线时无法判断，不显示。 */
const missingProfiles = computed(() =>
  props.sync.server_error
    ? []
    : state.form.profiles.filter((item) => !profiles.value.some((entry) => entry.id === item.profile_id)),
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
      now: props.sync.server.naming?.[part.key],
      custom: state.form.custom_naming[part.key],
    }
  }),
)
function setNaming(key: string, scheme: string | null) {
  if (scheme === null) delete state.form.naming[key]
  else state.form.naming[key] = scheme
  delete state.form.custom_naming[key]
}

// --- 同步状态 ---

const previewSheet = ref(false)
const isEmpty = computed(
  () => !state.form.profiles.length && !state.form.quality_size && !Object.keys(state.form.naming).length,
)
/** 已保存的选择与服务器现状的差异。 */
const pending = createResource(() => call('post', '/api/settings/servers/{server_id}/trash/preview', { path }))
const compare = () => {
  if (!isEmpty.value && !props.sync.server_error) void pending.load()
}
compare()
async function saveAndPreview() {
  if (!(await state.save()) || isEmpty.value) return
  previewSheet.value = true
  compare()
}
const totals = computed(() => countActions(pending.data.value))
const issues = computed(() => pending.data.value?.issues.length ?? 0)
/** 有未保存的修改或已全部取消时，之前的比较结果不再适用。 */
const compared = computed(
  () => !state.dirty && !isEmpty.value && !pending.loading.value && pending.data.value !== null,
)
const status = computed(() => {
  if (state.dirty) return { icon: PencilLine, title: '有修改还没有保存', detail: '保存后会列出对服务器的全部改动' }
  if (props.sync.server_error) {
    return { icon: TriangleAlert, title: `读取不到 ${serverLabel} 的当前配置`, detail: props.sync.server_error }
  }
  if (isEmpty.value) {
    return { icon: CircleDashed, title: '还没有选择同步内容', detail: '从下面的质量配置开始，写入前会先列出全部改动' }
  }
  if (pending.error.value) return { icon: TriangleAlert, title: '无法比较差异', detail: pending.error.value }
  if (!pending.data.value || pending.loading.value) {
    return { icon: RefreshCw, title: `正在与 ${serverLabel} 比较…`, detail: '' }
  }
  const applied = props.sync.applied_at ? `上次写入：${formatDateTime(props.sync.applied_at)}` : '尚未写入过'
  if (totals.value.total) {
    const parts = [
      totals.value.add && `新增 ${totals.value.add}`,
      totals.value.update && `更新 ${totals.value.update}`,
      totals.value.remove && `归零 ${totals.value.remove}`,
    ]
    return {
      icon: RefreshCw,
      title: `${totals.value.total} 项改动等待写入`,
      detail: `${parts.filter(Boolean).join(' · ')}\n${applied}`,
    }
  }
  if (issues.value) return { icon: TriangleAlert, title: `${issues.value} 个问题需要处理`, detail: applied }
  return { icon: CircleCheck, title: `${serverLabel} 与所选内容一致`, detail: applied }
})
type Section = 'profile' | 'sizes' | 'naming'
/** 某一部分的同步状态；还没有比较结果时为空。 */
function badge(section: Section, profileId?: number): { tone: 'ok' | 'warn'; label: string } | null {
  if (!compared.value) return null
  const sections: string[] = section === 'profile' ? ['profile', 'scores'] : [section]
  const count = (pending.data.value?.groups ?? [])
    .filter((group) => sections.includes(group.section) && (group.profile_id ?? undefined) === profileId)
    .reduce((sum, group) => sum + group.changes.length, 0)
  if (count) return { tone: 'warn', label: `${count} 项待写入` }
  // 问题和格式的匹配条件没有标明属于哪一部分，此时不能断言一致
  const formats = pending.data.value?.groups.some((group) => group.section === 'formats' && group.changes.length)
  return issues.value || (formats && section === 'profile') ? null : { tone: 'ok', label: '已一致' }
}

const { busy, run } = useAction()
const restore = () =>
  run('restore', async () => {
    const confirmed = await confirmDialog({
      title: '恢复到同步前？',
      message: `同步修改过的格式、分数、画质、文件大小和命名会恢复原样，首次同步之后您自己对它们的修改也会被覆盖。新增的格式会留在 ${serverLabel} 中，但不再计分。上面的选择会保留，不想再同步请改为「不同步」。`,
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
    <AppSection title="同步状态">
      <div class="status" role="status">
        <component :is="status.icon" class="status__icon" :size="22" :stroke-width="1.75" aria-hidden="true" />
        <span class="cell__body">
          <span class="cell__title status__title">{{ status.title }}</span>
          <span v-if="status.detail" class="cell__subtitle prewrap">{{ status.detail }}</span>
        </span>
        <button
          v-if="!state.dirty && (sync.server_error || pending.error.value)"
          type="button"
          class="button button--plain button--small"
          @click="sync.server_error ? emit('reload') : compare()"
        >
          重试
        </button>
      </div>
      <div v-if="compared && totals.total" class="status__action">
        <button type="button" class="button button--block" @click="previewSheet = true">查看改动并写入</button>
      </div>
      <template v-if="compared && pending.data.value">
        <p v-for="issue in pending.data.value.issues" :key="issue" class="notice notice--warn">
          <TriangleAlert :size="20" aria-hidden="true" />
          <span>{{ issue }}</span>
        </p>
        <p v-for="note in pending.data.value.notes" :key="note" class="notice notice--info">
          <Info :size="20" aria-hidden="true" />
          <span>{{ note }}</span>
        </p>
      </template>
    </AppSection>

    <AppSection
      title="质量配置"
      :footer="`决定优先下载哪个版本。直接更新 ${serverLabel} 中的这个质量配置，正在使用它的影片之后可能会重新下载分数更高的版本。`"
    >
      <p v-if="sync.server_error" class="offline">连接恢复后才能选择质量配置</p>
      <AppCell
        v-for="profile in profiles"
        :key="profile.id"
        action
        :title="profile.name"
        :subtitle="describeProfile(profile.id)"
        @click="editProfile(profile)"
      >
        <template v-if="choiceOf(profile.id) && badge('profile', profile.id)" #value>
          <StatusBadge :tone="badge('profile', profile.id)!.tone">{{ badge('profile', profile.id)!.label }}</StatusBadge>
        </template>
      </AppCell>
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
        title="查看与调整数值"
        :subtitle="customSizes ? `自己改过 ${customSizes} 种画质` : undefined"
        @click="sizeSheet = true"
      >
        <template v-if="badge('sizes')" #value>
          <StatusBadge :tone="badge('sizes')!.tone">{{ badge('sizes')!.label }}</StatusBadge>
        </template>
      </AppCell>
    </AppSection>

    <AppSection title="文件命名规则" footer="只影响之后新导入的文件，已有文件不会改名。">
      <template v-for="part in namingParts" :key="part.key">
        <SelectField
          :model-value="part.selected"
          :label="part.label"
          :options="part.options"
          @update:model-value="setNaming(part.key, $event)"
        >
          <template v-if="part.format || part.now" #note>
            <span v-if="part.now && part.now !== (part.custom ?? part.format)" class="naming">
              <strong>{{ serverLabel }} 现为</strong>{{ part.now }}
            </span>
            <span v-if="part.format && part.custom === undefined" class="naming">
              <strong>{{ part.now === part.format ? '已一致' : '写入后' }}</strong>{{ part.format }}
            </span>
            <button
              v-if="part.format && part.custom === undefined"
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

    <AppSection v-if="sync.can_restore">
      <AppCell
        action
        tone="danger"
        title="恢复到同步前"
        :subtitle="`把同步修改过的内容还原到 ${serverLabel} 原来的样子`"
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
    :server="sync.server_error ? null : sync.server"
    :server-label="serverLabel"
  />
  <TrashSizeSheet
    v-if="size"
    v-model="sizeSheet"
    v-model:sizes="state.form.sizes"
    :size="size"
    :server-type="sync.server_type"
    :current="sync.server.sizes ?? {}"
    :server-label="serverLabel"
  />
  <TrashPreviewSheet
    v-model="previewSheet"
    :server-id="serverId"
    :server-label="serverLabel"
    @changed="emit('reload')"
  />
</template>

<style scoped>
.status {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 14px var(--cell-x);
}

.status__icon {
  flex: none;
  color: var(--link);
}

.offline {
  padding: 14px var(--cell-x);
  color: var(--muted);
}

.status__title {
  font-weight: 600;
}

.status__action {
  padding: 0 var(--cell-x) 14px;
  border-top: 0 !important;
}

.naming {
  display: block;
  overflow-wrap: anywhere;
}

.naming strong {
  margin-right: 6px;
  color: var(--text);
  font-weight: 600;
}
</style>
