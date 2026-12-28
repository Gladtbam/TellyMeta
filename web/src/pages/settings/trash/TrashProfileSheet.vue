<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed, nextTick, ref, watch } from 'vue'
import type { TrashOptions, TrashProfileChoice, TrashServerState } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import BottomSheet from '@/components/BottomSheet.vue'
import SegmentedTabs from '@/components/SegmentedTabs.vue'
import { findInvalidControl } from '@/lib/form'
import { compareScores, guideQualities, isPicked, newChoice } from '@/lib/trash'
import TrashFormatFields from './TrashFormatFields.vue'
import TrashPresetPicker from './TrashPresetPicker.vue'
import TrashQualityFields from './TrashQualityFields.vue'

const props = defineProps<{
  profile: { id: number; name: string }
  options: TrashOptions
  /** 无法连接服务器时为空。 */
  server: TrashServerState | null
  serverLabel: string
}>()
const open = defineModel<boolean>({ required: true })
const choices = defineModel<TrashProfileChoice[]>('choices', { required: true })

const choice = computed(() => choices.value.find((item) => item.profile_id === props.profile.id))
const guide = computed(() => props.options.profiles.find((item) => item.id === choice.value?.guide_id) ?? null)
/** 已经选好推荐配置，或决定自己挑选格式。 */
const ready = computed(() => guide.value !== null || (choice.value !== undefined && isPicked(choice.value)))
const current = computed(() => props.server?.profiles?.find((item) => item.id === props.profile.id) ?? null)
const scores = computed(() =>
  ready.value && choice.value && props.server && current.value
    ? compareScores(props.options, guide.value, choice.value, props.server, current.value)
    : null,
)

const TABS = [
  { id: 'formats', label: '格式与分数' },
  { id: 'qualities', label: '画质与升级' },
] as const
const tab = ref<(typeof TABS)[number]['id']>('formats')

/** 正在选择推荐配置；还没有选择时直接显示列表。 */
const changing = ref(false)
const picking = computed(() => changing.value || !ready.value)
watch(open, () => {
  changing.value = false
  tab.value = 'formats'
})

const root = ref<HTMLElement | null>(null)
async function showTop() {
  await nextTick()
  root.value?.scrollIntoView({ block: 'start' })
}
const others = () => choices.value.filter((item) => item.profile_id !== props.profile.id)
function pick(id: string) {
  changing.value = false
  void showTop()
  if (id === choice.value?.guide_id) return
  // 各推荐配置的画质、格式与分数不同，更换后从指南的默认值开始
  choices.value = [...others(), newChoice(props.profile.id, id)]
}
function remove() {
  choices.value = others()
  open.value = false
}
function startPicking() {
  changing.value = true
  void showTop()
}

function finish() {
  const invalid = root.value && findInvalidControl(root.value)
  if (invalid) invalid.focus()
  else open.value = false
}
/** 离开标签页前先检查，避免无效的内容被隐藏。 */
function switchTab(next: typeof tab.value) {
  const invalid = root.value && findInvalidControl(root.value)
  if (invalid) invalid.focus()
  else tab.value = next
}
</script>

<template>
  <BottomSheet v-model="open" :title="profile.name">
    <div ref="root" class="stack">
      <template v-if="picking">
        <AppSection v-if="choice && !ready">
          <p class="notice notice--warn" role="alert">
            <TriangleAlert :size="20" aria-hidden="true" />
            <span>原来选择的推荐配置已从指南中移除，请重新选择。</span>
          </p>
        </AppSection>
        <p v-else class="lead">选一个推荐配置，把它的画质要求、格式与分数写入「{{ profile.name }}」，也可以自己挑格式。</p>
        <TrashPresetPicker
          :options="options"
          :selected="choice?.guide_id ?? null"
          :server-label="serverLabel"
          @pick="pick"
          @remove="remove"
        />
      </template>

      <template v-else-if="choice">
        <AppSection>
          <AppCell
            v-if="!guide"
            action
            title="自己挑格式"
            subtitle="画质和升级条件保持不变，只同步勾选的格式与分数"
            value="更换"
            @click="startPicking"
          />
          <AppCell
            v-else
            action
            :title="guide.name"
            :subtitle="`接受 ${(choice.qualities ?? guideQualities(guide)).join('、')}`"
            value="更换"
            @click="startPicking"
          />
        </AppSection>
        <SegmentedTabs v-if="guide" :model-value="tab" :tabs="[...TABS]" label="设置内容" @update:model-value="switchTab" />
        <TrashFormatFields
          v-if="!guide || tab === 'formats'"
          :key="`formats-${choice.guide_id}`"
          v-model="choice"
          :guide="guide"
          :options="options"
          :scores="scores"
          :server-label="serverLabel"
        />
        <TrashQualityFields
          v-else
          :key="`qualities-${guide.id}`"
          v-model="choice"
          :guide="guide"
          :current="current"
          :server-label="serverLabel"
        />
      </template>
    </div>

    <template v-if="ready" #footer>
      <button v-if="picking" type="button" class="button button--plain" @click="changing = false">返回</button>
      <button v-else type="button" class="button" @click="finish">
        {{ scores?.changes ? `完成（${scores.changes} 项分数将改动）` : '完成' }}
      </button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.lead {
  padding: 0 var(--cell-x);
  color: var(--muted);
  font-size: 0.9375rem;
}
</style>
