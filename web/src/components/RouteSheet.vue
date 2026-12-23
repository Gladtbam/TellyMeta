<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { call, type Schemas } from '@/api/client'
import { useAction } from '@/lib/action'
import { showDialog, showResult } from '@/lib/feedback'
import { findInvalidControl } from '@/lib/form'
import { describeDeliveredTarget, ROUTE_TARGETS, selectedAdmins, type RouteItem } from '@/lib/routes'
import { settings } from '@/stores/settings'
import AppSection from './AppSection.vue'
import BottomSheet from './BottomSheet.vue'
import ChipGroup from './ChipGroup.vue'
import CopyCell from './CopyCell.vue'
import NumberField from './NumberField.vue'
import SelectField from './SelectField.vue'
import SwitchCell from './SwitchCell.vue'

type Category = Schemas['NotificationRouteCategory']
type TargetType = Schemas['NotificationTargetType']

const props = defineProps<{ item: RouteItem | null }>()
const open = defineModel<boolean>({ required: true })

const form = reactive({
  mode: 'disabled',
  chatId: null as number | null,
  topicId: null as number | null,
  escalate: false,
  adminIds: [] as number[],
  events: [] as string[],
})
watch(open, (isOpen) => {
  if (!isOpen || !props.item) return
  const { config, mode, admins } = props.item
  form.mode = mode
  form.chatId = config?.target_chat_id ?? null
  form.topicId = config?.target_topic_id ?? null
  form.escalate = config?.escalate_admin_dm ?? false
  form.adminIds = selectedAdmins(config, admins)
  form.events = [...(config?.enabled_events ?? [])]
})

const targetOptions = computed(() =>
  (props.item?.targets ?? []).map((value) => ({ value, label: ROUTE_TARGETS[value] ?? value })),
)
const sends = computed(() => form.mode !== 'disabled' && form.mode !== 'inherit')
const canEscalate = computed(
  () => Boolean(props.item?.supportsEscalation) && sends.value && form.mode !== 'admin_dm_group',
)
const messagesAdmins = computed(
  () => form.mode === 'admin_dm_group' || (canEscalate.value && form.escalate),
)

const target = () => ({
  target_type: form.mode as TargetType,
  target_chat_id: form.chatId,
  target_topic_id: form.topicId,
  escalate_admin_dm: form.escalate,
  admin_ids: form.adminIds,
})

const root = ref<HTMLFormElement | null>(null)
function isValid(): boolean {
  const control = root.value && findInvalidControl(root.value)
  control?.focus()
  return !control
}

const { busy, run } = useAction<'save' | 'test'>()
const save = () =>
  run('save', async () => {
    const { item } = props
    if (!item || !isValid()) return
    const category = item.category as Category
    const result =
      form.mode === 'inherit' && item.serverId !== null
        ? await call('delete', '/api/settings/notification_routes/server/{server_id}/{category}', {
            path: { server_id: item.serverId, category },
          })
        : await call('put', '/api/settings/notification_routes', {
            body: {
              scope_type: item.serverId === null ? 'global' : 'server',
              server_id: item.serverId,
              category,
              enabled_events: form.events,
              ...target(),
            },
          })
    open.value = false
    void settings.routes.load()
    showResult(result.message, '通知路由已保存')
  })

const test = () =>
  run('test', async () => {
    const { item } = props
    if (!item || !isValid()) return
    const result = await call('post', '/api/settings/notifications/test', {
      body: {
        category: item.category as Category,
        server_id: item.serverId,
        message: '这是一条系统通知通路测试消息。',
        // 跟随全局时测试当前实际生效的目标
        ...(form.mode === 'inherit' ? { escalate_admin_dm: false } : target()),
      },
      allowFailure: true,
    })
    const describe = (raw: string) => describeDeliveredTarget(raw, item.admins)
    const targets = result.delivered_targets?.map(describe).join('\n')
    const details = [result.message, targets, result.success && result.error]
      .filter(Boolean)
      .map((text) => String(text).replace(/admin_dm:\d+/g, describe))
    void showDialog(details.join('\n'), { title: result.success ? '测试消息已发送' : '测试消息未送达' })
  })
</script>

<template>
  <BottomSheet v-model="open" :title="item?.label ?? ''">
    <form v-if="item" ref="root" class="stack" novalidate @submit.prevent="save">
      <AppSection :footer="item.description">
        <SelectField v-model="form.mode" label="发送到" :options="targetOptions" />
        <template v-if="form.mode === 'forum_topic' || form.mode === 'chat_or_channel'">
          <NumberField
            v-model="form.chatId"
            label="群组或频道 ID"
            :note="form.mode === 'forum_topic' ? '留空表示主群' : '以 -100 开头的数字'"
            :optional="form.mode === 'forum_topic'"
            placeholder="-100…"
          />
          <NumberField v-if="form.mode === 'forum_topic'" v-model="form.topicId" label="话题 ID" :min="1" />
        </template>
        <SwitchCell
          v-if="canEscalate"
          v-model="form.escalate"
          title="严重故障同时私聊管理员"
        />
        <ChipGroup
          v-if="messagesAdmins && item.admins.length"
          v-model="form.adminIds"
          label="私聊接收人"
          note="不选则发给全部管理员，包括以后新增的。"
          :options="item.admins"
        />
        <ChipGroup
          v-if="item.events.length && form.mode !== 'inherit' && (sends || item.serverId === null)"
          v-model="form.events"
          label="额外通知"
          :options="item.events"
        />
      </AppSection>
      <AppSection footer="不清楚话题 ID 时，把这条指令发到目标话题里即可完成绑定。">
        <CopyCell title="话题绑定指令" :value="item.bindCommand" notice="已复制，请发送到目标话题" />
      </AppSection>
    </form>
    <template #footer>
      <button type="button" class="button button--plain" :disabled="busy !== null" @click="test">
        {{ busy === 'test' ? '正在发送…' : '测试发送' }}
      </button>
      <button type="button" class="button" :disabled="busy !== null" @click="save">
        {{ busy === 'save' ? '正在保存…' : '保存' }}
      </button>
    </template>
  </BottomSheet>
</template>
