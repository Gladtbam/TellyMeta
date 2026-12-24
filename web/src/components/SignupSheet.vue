<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed, ref, watch } from 'vue'
import { call } from '@/api/client'
import type { AvailableServer, UserInfo } from '@/api/types'
import { useAction } from '@/lib/action'
import { showCredentialResult } from '@/lib/credentials'
import { showToast } from '@/lib/feedback'
import { activeDiscount, me } from '@/stores/me'
import AppCell from './AppCell.vue'
import AppSection from './AppSection.vue'
import BottomSheet from './BottomSheet.vue'
import PriceTag from './PriceTag.vue'
import ServerTypeCell from './ServerTypeCell.vue'

const props = defineProps<{ server: AvailableServer | null; user: UserInfo }>()
const open = defineModel<boolean>({ required: true })

const verification = ref('')
watch(open, (isOpen) => {
  if (isOpen) verification.value = ''
})

const discount = computed(() => (activeDiscount.value?.apply_register ? activeDiscount.value : null))

/** 暂时不能注册的原因；为空表示可以注册。 */
const blocker = computed(() => {
  if (!props.server) return ''
  if (!props.server.can_register) return props.server.reason || '当前未开放注册'
  if (!props.user.is_group_member) return '请先加入群组后再注册'
  if (!props.user.has_username) return '请先在 Telegram 中设置用户名'
  return ''
})

const { busy, run } = useAction()
function signup() {
  const server = props.server
  if (!server) return
  const input = verification.value.trim()
  if (server.has_external_verification && !input) return showToast('请先填写验证信息')
  void run('signup', async () => {
    const result = await call('post', '/api/miniapp/signup/{server_id}', {
      path: { server_id: server.server_id },
      query: { verification_input: input || undefined },
      idempotent: true,
    })
    open.value = false
    void me.load()
    showCredentialResult(result, '注册成功')
  })
}
</script>

<template>
  <BottomSheet v-model="open" :title="server ? `注册 ${server.server_name}` : ''">
    <template v-if="server">
      <AppSection>
        <ServerTypeCell :type="server.server_type" />
        <AppCell title="服务地址" :subtitle="server.server_url" />
        <AppCell v-if="server.requires_points" title="所需积分">
          <template #value>
            <PriceTag
              :cost="server.points_cost"
              :base="discount ? server.base_points_cost : undefined"
              :label="discount?.label"
            />
          </template>
        </AppCell>
        <AppCell v-else title="注册状态" :value="server.status_label" />
      </AppSection>

      <AppSection v-if="server.tos" title="用户协议">
        <p class="tos prewrap">{{ server.tos }}</p>
      </AppSection>

      <AppSection v-if="blocker">
        <p class="notice notice--warn"><TriangleAlert :size="20" aria-hidden="true" />{{ blocker }}</p>
      </AppSection>
      <AppSection v-else-if="server.has_external_verification" title="身份验证">
        <div class="field">
          <label class="field__label" for="signup-verification">验证码或邀请链接后缀</label>
          <input
            id="signup-verification"
            v-model="verification"
            class="input"
            autocomplete="off"
            autocapitalize="off"
          />
          <p class="field__note">只填写验证码本身，每个验证码只能使用一次。</p>
        </div>
      </AppSection>
    </template>

    <template v-if="!blocker" #footer>
      <button type="button" class="button" :disabled="busy !== null" @click="signup">
        {{ busy ? '正在注册…' : server?.tos ? '同意协议并注册' : '注册' }}
      </button>
    </template>
  </BottomSheet>
</template>

<style scoped>
.tos {
  padding: 14px var(--cell-x);
  color: var(--muted);
  font-size: 0.875rem;
  line-height: 1.6;
}
</style>
