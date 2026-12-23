<script setup lang="ts">
import { useRouter } from 'vue-router'
import { call } from '@/api/client'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { confirmDialog } from '@/lib/feedback'
import { createResource } from '@/lib/resource'
import { telegramUser } from '@/lib/telegram'

const router = useRouter()

const { data, error, loading, load } = createResource(() => call('get', '/api/settings/admins'))
void load()

type Admin = NonNullable<typeof data.value>[number]

const describe = (admin: Admin) =>
  [
    admin.is_creator && '群组创建者',
    !admin.is_group_admin && '已不是群管理员',
    admin.username && `@${admin.username}`,
    `ID ${admin.id}`,
  ]
    .filter(Boolean)
    .join(' · ')

async function toggle(userId: number, next: boolean) {
  const leaving = userId === telegramUser?.id && !next
  if (leaving) {
    const confirmed = await confirmDialog({
      title: '取消自己的管理员权限？',
      message: '取消后您会立即离开系统设置，需要由其他管理员重新开启。',
      confirmText: '取消权限',
      danger: true,
    })
    if (!confirmed) return
  }
  const result = await call('post', '/api/settings/admins/{user_id}/toggle', { path: { user_id: userId } })
  const admin = data.value?.find((item) => item.id === userId)
  if (admin) admin.is_bot_admin = result.new_state ?? next
  if (leaving) await router.replace('/')
}
</script>

<template>
  <AppSection footer="开启后，对方可以使用全部管理命令和这里的系统设置。群组创建者始终拥有权限；群组转让后，请在这里关闭原创建者的权限。">
    <StateView v-if="!data?.length" :loading="loading" :error="error" empty="没有读取到群管理员" @retry="load" />
    <SwitchCell
      v-for="admin in data"
      :key="admin.id"
      :model-value="admin.is_bot_admin"
      :title="admin.name"
      :subtitle="describe(admin)"
      :disabled="admin.is_creator && admin.is_bot_admin"
      :save="(next) => toggle(admin.id, next)"
    />
  </AppSection>
</template>
