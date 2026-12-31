<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { useSystemForm } from '@/stores/settings'

const state = useSystemForm(
  (s) => s.giveaways,
  (form) => call('post', '/api/settings/system/giveaways', { body: form }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection
      footer="开启后，成员可以用自己的积分发红包，等于允许成员之间转让积分。关闭后只有 Bot 管理员能发，已经发出的红包照常领取和退回。"
    >
      <SwitchCell v-model="state.form.red_packet_members_can_send" title="允许成员发红包" />
    </AppSection>

    <AppSection
      v-if="state.form.red_packet_members_can_send"
      title="成员发红包的限制"
      footer="用来防止小号攒积分再转给大号。Bot 管理员不受限制。"
    >
      <NumberField
        v-model="state.form.red_packet_daily_points"
        label="每人每天最多发出"
        note="0 表示不限；退回的积分不计入"
        unit="积分"
        :min="0"
        :max="1000000"
      />
      <NumberField
        v-model="state.form.red_packet_min_shares"
        label="至少分成"
        unit="个"
        :min="1"
        :max="100"
      />
    </AppSection>

    <AppSection title="红包">
      <NumberField
        v-model="state.form.red_packet_expire_hours"
        label="多久后到期"
        note="到期后不能再抢，没抢完的积分退回给发送者"
        unit="小时"
        :min="1"
        :max="168"
      />
    </AppSection>

    <AppSection title="发送位置" footer="群开启了话题功能时才需要填写，对红包和抽奖都生效。">
      <NumberField
        v-model="state.form.giveaway_topic_id"
        label="话题 ID"
        note="0 表示发到默认话题"
        :min="0"
        :max="2147483647"
      />
    </AppSection>
  </AppForm>
</template>
