<script setup lang="ts">
import { call } from '@/api/client'
import AppCell from '@/components/AppCell.vue'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import TextField from '@/components/TextField.vue'
import { useSystemForm } from '@/stores/settings'

const state = useSystemForm(
  (s) => ({
    blocked_usernames: s.blocked_usernames,
    blocked_username_words: s.blocked_username_words,
  }),
  (form) => call('post', '/api/settings/system/usernames', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      title="整个用户名"
      footer="不区分大小写，也会拦住前后加数字或中间加 _ - 的写法。例如填 admin，不能使用 Admin_01，但可以使用 badminton。"
    >
      <TextField
        v-model="state.form.blocked_usernames"
        label="不能用作用户名"
        placeholder="例如：&#10;admin&#10;root"
        note="每行一个。"
        :rows="8"
        code
      />
    </AppSection>

    <AppSection title="包含内容" footer="适合「官方」「客服」这类词，不要填太短的字母，否则会误伤正常的用户名。">
      <TextField
        v-model="state.form.blocked_username_words"
        label="不能出现在用户名中"
        placeholder="例如：&#10;官方&#10;客服"
        note="每行一个，出现在任何位置都不能使用。"
        :rows="5"
        code
      />
    </AppSection>

    <AppSection title="生效范围" footer="注册、使用注册码和改名时检查；被拒绝时不扣积分，注册码也不会用掉。">
      <AppCell title="已有账号" value="不受影响" />
      <AppCell title="Bot 管理员" value="不受限制" />
    </AppSection>
  </AppForm>
</template>
