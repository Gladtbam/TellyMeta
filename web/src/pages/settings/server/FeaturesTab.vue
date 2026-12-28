<script setup lang="ts">
import { TriangleAlert } from '@lucide/vue'
import { computed, ref } from 'vue'
import AppCell from '@/components/AppCell.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SelectField from '@/components/SelectField.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import { useSystem } from '@/stores/settings'
import type { ServerForm } from './form'
import LibrarySheet from './LibrarySheet.vue'
import NsfwSheet from './NsfwSheet.vue'
import PriceFields from './PriceFields.vue'

defineProps<{ serverId: number | null }>()
const form = defineModel<ServerForm>({ required: true })
const system = useSystem()

const pricingModes = [
  { value: 'fixed' as const, label: '固定积分' },
  { value: 'ratio' as const, label: '续期价格的比例' },
]

const paidRequests = computed(() => system.value.enable_points && system.value.enable_points_request)
const requestIsFree = computed(() =>
  form.value.request_points_mode === 'fixed'
    ? !form.value.request_points_fixed
    : !form.value.request_points_ratio,
)
function makeRequestsFree() {
  form.value.request_points_mode = 'fixed'
  form.value.request_points_fixed = 0
  form.value.request_points_ratio = 0
}

const renameIsFree = computed(() =>
  form.value.rename_points_mode === 'fixed'
    ? !form.value.rename_points_fixed
    : !form.value.rename_points_ratio,
)
function makeRenamesFree() {
  form.value.rename_points_mode = 'fixed'
  form.value.rename_points_fixed = 0
  form.value.rename_points_ratio = 0
}

const packsAvailable = computed(
  () =>
    system.value.enable_points &&
    system.value.enable_points_traffic_pack &&
    (form.value.traffic_quota_gib ?? 0) > 0,
)

const nsfwOpen = ref(false)
const librariesOpen = ref(false)
</script>

<template>
  <AppSection title="求片">
    <SwitchCell v-model="form.allow_request" title="允许求片" />
    <template v-if="form.allow_request">
      <PriceFields
        v-if="paidRequests"
        v-model:mode="form.request_points_mode"
        v-model:fixed="form.request_points_fixed"
        v-model:ratio="form.request_points_ratio"
        label="每次求片"
      />
      <AppCell v-else-if="requestIsFree" title="每次求片" value="免费" />
      <template v-else>
        <p class="notice notice--warn">
          <TriangleAlert :size="20" aria-hidden="true" />
          「使用积分求片」已在全局关闭，这台服务器设置了价格，用户暂时无法求片。
        </p>
        <AppCell action tone="accent" title="改为免费求片" @click="makeRequestsFree" />
      </template>
      <AppCell
        v-if="serverId !== null"
        action
        title="求片媒体库"
        subtitle="选择每个媒体库使用的 Sonarr 或 Radarr"
        @click="librariesOpen = true"
      />
    </template>
  </AppSection>

  <AppSection
    v-if="system.enable_points"
    title="修改用户名"
    footer="账号被安全锁定后可以免费修改一次，之后按这里的价格收费。没有改成会退回积分。"
  >
    <PriceFields
      v-if="system.enable_points_rename"
      v-model:mode="form.rename_points_mode"
      v-model:fixed="form.rename_points_fixed"
      v-model:ratio="form.rename_points_ratio"
      label="每次改名"
    />
    <AppCell v-else-if="renameIsFree" title="每次改名" value="免费" />
    <template v-else>
      <p class="notice notice--warn">
        <TriangleAlert :size="20" aria-hidden="true" />
        使用积分改名已在全局关闭，这台服务器设置了价格，用户只能使用安全锁定后的免费机会。
      </p>
      <AppCell action tone="accent" title="改为免费改名" @click="makeRenamesFree" />
    </template>
  </AppSection>

  <AppSection title="内容">
    <SwitchCell v-model="form.allow_subtitle_upload" title="允许上传字幕" />
    <SwitchCell
      v-if="system.enable_llm_translate"
      v-model="form.enable_llm_translate"
      title="翻译元数据"
    />
    <SwitchCell
      v-model="form.nsfw_enabled"
      title="允许用户开启 NSFW"
      subtitle="关闭后会撤销所有已有账号的 NSFW 权限"
    />
    <AppCell
      v-if="serverId !== null"
      action
      title="NSFW 媒体库"
      subtitle="选择哪些媒体库属于 NSFW"
      @click="nsfwOpen = true"
    />
  </AppSection>

  <AppSection
    v-if="system.enable_watch_time"
    title="播放时长"
    :footer="
      form.enable_watch_time && form.enable_watch_time_renewal
        ? '本周期播放时长达到门槛的用户可以免费续期。'
        : undefined
    "
  >
    <SwitchCell v-model="form.enable_watch_time" title="统计播放时长" />
    <template v-if="form.enable_watch_time">
      <SwitchCell v-model="form.enable_watch_time_renewal" title="达到时长免费续期" />
      <NumberField
        v-if="form.enable_watch_time_renewal"
        v-model="form.renewal_threshold_hours"
        label="时长门槛"
        note="0 表示还没有设定，用户无法免费续期"
        unit="小时"
        :min="0"
        step="any"
      />
    </template>
  </AppSection>

  <AppSection v-if="system.enable_traffic" title="流量">
    <SwitchCell v-model="form.enable_traffic" title="统计流量" />
    <template v-if="form.enable_traffic">
      <NumberField
        v-model="form.traffic_quota_gib"
        label="每月配额"
        note="0 表示不限"
        unit="GiB"
        :min="0"
        step="any"
      />
      <SwitchCell v-model="form.enable_traffic_alert" title="用量提醒" subtitle="用到 80% 和 100% 时通知用户" />
      <SwitchCell
        v-model="form.enable_traffic_auto_suspend"
        title="超出后自动停用"
        subtitle="账号不会被删除，重置或补充流量后恢复"
      />
      <template v-if="packsAvailable">
        <SwitchCell
          v-model="form.allow_traffic_pack"
          title="允许兑换流量包"
          subtitle="仅当期有效，重置时清零"
        />
        <template v-if="form.allow_traffic_pack">
          <NumberField
            v-model="form.traffic_pack_size_gib"
            label="每包容量"
            unit="GiB"
            :min="0.01"
            step="any"
          />
          <SelectField v-model="form.traffic_pack_points_mode" label="计价方式" :options="pricingModes" />
          <NumberField
            v-if="form.traffic_pack_points_mode === 'fixed'"
            v-model="form.traffic_pack_points_fixed"
            label="每包价格"
            unit="积分"
            :min="1"
          />
          <NumberField
            v-else
            v-model="form.traffic_pack_points_ratio"
            label="价格比例"
            note="0.5 表示续期价格的 50%，最低 1 积分"
            :min="0.01"
            step="any"
          />
        </template>
      </template>
    </template>
  </AppSection>

  <template v-if="serverId !== null">
    <NsfwSheet v-model="nsfwOpen" :server-id="serverId" />
    <LibrarySheet v-model="librariesOpen" :server-id="serverId" />
  </template>
</template>
