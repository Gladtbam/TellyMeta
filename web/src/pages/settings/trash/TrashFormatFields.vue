<script setup lang="ts">
import { ChevronRight } from '@lucide/vue'
import { computed, reactive, ref } from 'vue'
import type { TrashFormatGroup, TrashGuideFormat, TrashGuideProfile, TrashOptions, TrashProfileChoice } from '@/api/types'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import SearchBox from '@/components/SearchBox.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { type compareScores, groupLabel, groupsOf, guideScore, isFixed, isGroupOn, isScoreChanged, setChoice } from '@/lib/trash'
import TrashFormatRow from './TrashFormatRow.vue'

const MAX_RESULTS = 30
const BASE = 'base'
const ADDED = 'added'

const props = defineProps<{
  guide: TrashGuideProfile
  options: TrashOptions
  /** 无法连接服务器时为空。 */
  scores: ReturnType<typeof compareScores> | null
  serverLabel: string
}>()
const choice = defineModel<TrashProfileChoice>({ required: true })

const formats = computed(() => new Map(props.options.formats.map((item) => [item.id, item])))
const groups = computed(() => groupsOf(props.options, props.guide.id))
/** 默认启用的分组排在前面；切换开关时不重新排列。 */
const orderedGroups = computed(() => [
  ...groups.value.filter((group) => group.default),
  ...groups.value.filter((group) => !group.default),
])
/** 格式 → 所在的分组，同一个格式可能出现在多个分组中。 */
const memberships = computed(() => {
  const found = new Map<string, TrashFormatGroup[]>()
  for (const group of groups.value) {
    for (const format of group.formats) found.set(format.id, [...(found.get(format.id) ?? []), group])
  }
  return found
})

// --- 每一行 ---

const isBase = (id: string) => props.guide.format_ids.includes(id)
const isAdded = (id: string) => choice.value.extra_formats?.includes(id) ?? false
type Member = TrashFormatGroup['formats'][number]
const isMemberOn = (group: TrashFormatGroup, member: Member) =>
  isBase(member.id) ||
  (isGroupOn(choice.value, group) && (member.required || (choice.value.formats?.[member.id] ?? member.default)))

function setMember(member: Member, on: boolean) {
  setChoice((choice.value.formats ??= {}), member.id, on, member.default)
}
function setAdded(id: string, on: boolean) {
  const added = choice.value.extra_formats ?? []
  choice.value.extra_formats = on ? [...added, id] : added.filter((item) => item !== id)
}
function setGroup(group: TrashFormatGroup, on: boolean) {
  setChoice((choice.value.groups ??= {}), group.id, on, group.default)
}
function setScore(id: string, value: number | null) {
  const scores = (choice.value.scores ??= {})
  if (value === null) delete scores[id]
  else scores[id] = value
}

interface Row {
  format: TrashGuideFormat
  on: boolean
  fixed: boolean
  disabled: boolean
  toggle: (on: boolean) => void
}
function row(id: string, group?: TrashFormatGroup, member?: Member): Row[] {
  const format = formats.value.get(id)
  if (!format) return []
  if (group && member) {
    return [
      {
        format,
        on: isMemberOn(group, member),
        fixed: isFixed(props.guide, member),
        disabled: !isGroupOn(choice.value, group),
        toggle: (on) => setMember(member, on),
      },
    ]
  }
  if (isBase(id)) return [{ format, on: true, fixed: true, disabled: false, toggle: () => {} }]
  return [{ format, on: isAdded(id), fixed: false, disabled: false, toggle: (on) => setAdded(id, on) }]
}

// --- 分组 ---

const blocks = computed(() => {
  const list = [
    { id: BASE, title: '固定包含', description: '', group: undefined, rows: props.guide.format_ids.flatMap((id) => row(id)) },
    ...orderedGroups.value.map((group) => ({
      id: group.id,
      title: groupLabel(group.name),
      description: group.description,
      group,
      rows: group.formats.flatMap((member) => row(member.id, group, member)),
    })),
  ]
  const added = (choice.value.extra_formats ?? []).filter((id) => !isBase(id) && !memberships.value.has(id))
  if (added.length) {
    list.push({ id: ADDED, title: '另外添加', description: '', group: undefined, rows: added.flatMap((id) => row(id)) })
  }
  return list
})
function summary(block: (typeof blocks.value)[number]): string {
  if (block.group && !isGroupOn(choice.value, block.group)) return `未启用 · ${block.rows.length} 个格式`
  const on = block.rows.filter((item) => item.on).length
  const changed = block.rows.filter((item) => {
    const score = props.scores?.guideFormats.get(item.format.id)
    return score && isScoreChanged(score)
  }).length
  const parts = [on === block.rows.length ? `${on} 个格式` : `已选 ${on} / ${block.rows.length}`]
  if (changed) parts.push(`${changed} 项将改动`)
  const custom = block.rows.filter((item) => item.on && item.format.id in (choice.value.scores ?? {})).length
  if (custom) parts.push(`${custom} 项自己改过`)
  return parts.join(' · ')
}
const expanded = reactive(new Set([BASE]))
function toggle(id: string) {
  if (!expanded.delete(id)) expanded.add(id)
}

// --- 搜索 ---

const keyword = ref('')
const found = computed(() => {
  const text = keyword.value.trim().toLowerCase()
  if (!text) return null
  return props.options.formats
    .filter((item) => item.name.toLowerCase().includes(text))
    .flatMap((item) => {
      // 没有启用的分组不影响单独添加，因此优先显示已启用的分组
      const own = memberships.value.get(item.id) ?? []
      const group = own.find((entry) => isGroupOn(choice.value, entry)) ?? own[0]
      const member = group?.formats.find((entry) => entry.id === item.id)
      const place = isBase(item.id) ? '固定包含' : group ? groupLabel(group.name) : ''
      return row(item.id, isBase(item.id) ? undefined : group, member).map((entry) => ({ ...entry, place, group }))
    })
})
</script>

<template>
  <div class="stack">
    <div>
      <p class="lead">分数越高越优先下载，-10000 相当于不要。点分数可以直接修改。</p>
      <SearchBox v-model="keyword" :label="`搜索全部 ${options.formats.length} 个格式`" />
    </div>

    <AppSection v-if="found" :title="`找到 ${found.length} 个`">
      <p v-if="!found.length" class="empty">没有名称包含「{{ keyword.trim() }}」的格式</p>
      <template v-for="item in found.slice(0, MAX_RESULTS)" :key="item.format.id">
        <p v-if="item.place" class="place">
          {{ item.place }}
          <button
            v-if="item.disabled && item.group"
            type="button"
            class="text-button"
            @click="setGroup(item.group, true)"
          >
            启用这个分组
          </button>
        </p>
        <TrashFormatRow
          class="found"
          :on="item.on"
          :custom="choice.scores?.[item.format.id] ?? null"
          :name="item.format.name"
          :guide="guideScore(item.format, guide.score_set)"
          :fixed="item.fixed"
          :disabled="item.disabled"
          :score="scores?.guideFormats.get(item.format.id)"
          :server-label="serverLabel"
          @update:on="item.toggle"
          @update:custom="setScore(item.format.id, $event)"
        />
      </template>
      <p v-if="found.length > MAX_RESULTS" class="empty">只显示前 {{ MAX_RESULTS }} 个，请输入更完整的名称</p>
    </AppSection>

    <AppSection v-else title="格式" footer="打勾的格式会同步到服务器，灰色的勾由指南固定，不需要时把分数改为 0。格式名称为指南原文。">
      <div v-for="block in blocks" :key="block.id">
        <div class="group">
          <button
            type="button"
            class="cell group__main"
            :aria-expanded="expanded.has(block.id)"
            @click="toggle(block.id)"
          >
            <ChevronRight class="group__arrow" :size="18" aria-hidden="true" />
            <span class="cell__body">
              <span class="cell__title">{{ block.title }}</span>
              <span class="cell__subtitle">{{ summary(block) }}</span>
            </span>
          </button>
          <input
            v-if="block.group"
            class="switch group__switch"
            type="checkbox"
            role="switch"
            :aria-label="`启用「${block.title}」`"
            :checked="isGroupOn(choice, block.group)"
            @change="setGroup(block.group, ($event.target as HTMLInputElement).checked)"
          />
        </div>
        <template v-if="expanded.has(block.id)">
          <p v-if="block.description" class="description prewrap">{{ block.description }}</p>
          <TrashFormatRow
            v-for="item in block.rows"
            :key="item.format.id"
            class="member"
            :on="item.on"
            :custom="choice.scores?.[item.format.id] ?? null"
            :name="item.format.name"
            :guide="guideScore(item.format, guide.score_set)"
            :fixed="item.fixed"
            :disabled="item.disabled"
            :score="scores?.guideFormats.get(item.format.id)"
            :server-label="serverLabel"
            @update:on="item.toggle"
            @update:custom="setScore(item.format.id, $event)"
          />
        </template>
      </div>
    </AppSection>

    <AppSection
      v-if="!found"
      title="不在上面的格式"
      :footer="`包括您自己在 ${serverLabel} 中添加的格式。默认保持原来的分数，不会改动。`"
    >
      <AppCell
        v-for="item in scores?.others ?? []"
        :key="item.name"
        :title="item.name"
        :subtitle="item.after === item.current ? '不会改动' : `写入后 ${item.after}`"
        :value="item.current ?? 0"
      />
      <p v-if="scores && !scores.others.length" class="empty">{{ serverLabel }} 中没有其他计分的格式</p>
      <SwitchCell
        :model-value="choice.reset_unmatched ?? false"
        title="全部改为 0 分"
        @update:model-value="choice.reset_unmatched = $event"
      />
    </AppSection>
  </div>
</template>

<style scoped>
.lead {
  padding: 0 var(--cell-x);
  color: var(--muted);
  font-size: 0.875rem;
}

.lead + * {
  margin-top: 10px;
}

.group {
  display: flex;
  align-items: center;
}

.group__main {
  flex: 1;
  min-width: 0;
}

.group__arrow {
  flex: none;
  margin-left: -4px;
  color: var(--muted);
  transition: transform 0.18s;
}

[aria-expanded='true'] > .group__arrow {
  transform: rotate(90deg);
}

.group__switch {
  margin-right: var(--cell-x);
}

.member,
.found {
  border-top: 1px solid var(--line);
}

.place + .found {
  border-top: 0;
}

.description,
.place,
.empty {
  padding: 10px var(--cell-x);
  color: var(--muted);
  font-size: 0.8125rem;
}

.description {
  padding-top: 0;
}

.place {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 0;
}
</style>
