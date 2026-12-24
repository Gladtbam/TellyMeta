<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { call } from '@/api/client'
import type { ServerConfig, ServerCreate } from '@/api/types'
import AppForm from '@/components/AppForm.vue'
import SegmentedTabs from '@/components/SegmentedTabs.vue'
import { useAction } from '@/lib/action'
import { confirmDialog, showDialog, showResult } from '@/lib/feedback'
import { useForm } from '@/lib/form'
import { serverKind } from '@/lib/server'
import { settings } from '@/stores/settings'
import ConnectionTab from './ConnectionTab.vue'
import FeaturesTab from './FeaturesTab.vue'
import { newServerForm, toCreatePayload, toPolicyPayload, toServerForm, toUpdatePayload } from './form'
import ManageTab from './ManageTab.vue'
import NotifyTab from './NotifyTab.vue'
import PolicyTab from './PolicyTab.vue'
import ProcessingTab from './ProcessingTab.vue'
import RegistrationTab from './RegistrationTab.vue'

type Tab = 'connection' | 'registration' | 'features' | 'policy' | 'processing' | 'notify' | 'manage'

const props = defineProps<{ server: ServerConfig | null }>()
const emit = defineEmits<{ saved: [] }>()
const route = useRoute()
const router = useRouter()

const saved = computed(() => (props.server ? toServerForm(props.server) : newServerForm()))
let message = ''
const state = useForm(saved.value, async (form) => {
  const result = props.server
    ? await call('patch', '/api/settings/servers/{server_id}', {
        path: { server_id: props.server.id },
        body: toUpdatePayload(form, saved.value),
      })
    : await call('post', '/api/settings/servers', { body: toCreatePayload(form) as ServerCreate })
  message = result.message ?? ''
})
watch(saved, (next) => {
  if (!state.dirty) state.reset(next)
})

const kind = computed(() => serverKind(state.form.server_type))
const tabs = computed(() => {
  const list: { id: Tab; label: string }[] = [{ id: 'connection', label: '连接' }]
  if (kind.value === 'media') {
    list.push(
      { id: 'registration', label: '注册' },
      { id: 'features', label: '功能' },
      { id: 'policy', label: '权限' },
    )
  }
  if (kind.value === 'arr') list.push({ id: 'processing', label: '处理' })
  if (props.server) list.push({ id: 'notify', label: '通知' }, { id: 'manage', label: '管理' })
  return list
})
const linkedTab = (['notify', 'manage'] as const).find((id) => id === route.query.tab)
const tab = ref<Tab>((props.server && linkedTab) || 'connection')

const appForm = ref<InstanceType<typeof AppForm> | null>(null)
function showInvalid(control: HTMLElement) {
  const panel = control.closest<HTMLElement>('[data-tab]')
  if (panel) tab.value = panel.dataset.tab as Tab
}

async function save() {
  if (!(await state.save())) return
  await settings.servers.load()
  // 新增服务器后才会生成通知路由的初始状态
  void settings.routes.load()
  if (props.server) {
    emit('saved')
  } else {
    // 继续完成 Webhook、媒体库绑定等只能在添加后进行的设置
    const created = settings.servers.data.value?.find((item) => item.name === state.form.name.trim())
    await router.replace(created ? `/settings/servers/${created.id}` : '/settings')
  }
  showResult(message, props.server ? '配置已保存' : '服务器已添加')
}

/** 权限模板只对新账号生效；修改后可选择同时应用到已有账号。 */
const canSync = computed(
  () =>
    props.server !== null &&
    kind.value === 'media' &&
    state.form.policy.enabled &&
    JSON.stringify(state.form.policy) !== JSON.stringify(saved.value.policy),
)
const { busy, run } = useAction()
const saveAndSync = () =>
  run('sync', async () => {
    const { server } = props
    if (!server || !(await appForm.value?.validate())) return
    const confirmed = await confirmDialog({
      title: '保存并应用到已有账号？',
      message:
        '本页的修改会全部保存，权限模板会应用到这台服务器上的所有已有账号。\n账号的停用状态、管理员权限和 NSFW 媒体库范围不受影响。',
      confirmText: '保存并应用',
    })
    if (!confirmed) return
    const policy = toPolicyPayload(state.form.policy)
    if (!(await state.save())) return
    emit('saved')
    const result = await call('post', '/api/settings/servers/{server_id}/sync_default_policy', {
      path: { server_id: server.id },
      body: policy,
      allowFailure: true,
    })
    const text = [result.message, message !== '配置已保存' && message].filter(Boolean).join('\n')
    if (result.success) showResult(text, '已应用到已有账号')
    else void showDialog(text, { title: '部分账号未应用' })
  })
</script>

<template>
  <p v-if="server" class="page__lead">{{ server.name }}</p>
  <SegmentedTabs v-if="tabs.length > 1" v-model="tab" label="服务器设置" :tabs="tabs" />
  <AppForm
    ref="appForm"
    class="section"
    :dirty="state.dirty"
    :saving="state.saving"
    :save-label="server ? undefined : '添加服务器'"
    @save="save"
    @reset="state.reset()"
    @invalid="showInvalid"
  >
    <div v-show="tab === 'connection'" data-tab="connection" class="stack">
      <ConnectionTab v-model="state.form" :server="server" />
    </div>
    <template v-if="kind === 'media'">
      <div v-show="tab === 'registration'" data-tab="registration" class="stack">
        <RegistrationTab v-model="state.form" />
      </div>
      <div v-show="tab === 'features'" data-tab="features" class="stack">
        <FeaturesTab v-model="state.form" :server-id="server?.id ?? null" />
      </div>
      <div v-show="tab === 'policy'" data-tab="policy" class="stack">
        <PolicyTab v-model="state.form" />
      </div>
    </template>
    <div v-if="kind === 'arr'" v-show="tab === 'processing'" data-tab="processing" class="stack">
      <ProcessingTab v-model="state.form" />
    </div>
    <template v-if="server">
      <div v-if="tab === 'notify'" class="stack"><NotifyTab :server="server" /></div>
      <div v-if="tab === 'manage'" class="stack"><ManageTab :server="server" /></div>
    </template>

    <template v-if="canSync" #actions>
      <button type="submit" class="button button--plain" :disabled="state.saving || busy !== null">仅保存</button>
      <button
        type="button"
        class="button button--grow"
        :disabled="state.saving || busy !== null"
        @click="saveAndSync"
      >
        {{ busy ? '正在应用…' : '保存并应用到已有账号' }}
      </button>
    </template>
  </AppForm>
</template>
