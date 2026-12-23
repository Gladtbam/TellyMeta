<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import TextField from '@/components/TextField.vue'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    udp_host: s.traffic_udp_host,
    udp_port: s.traffic_udp_port,
    flush_interval_seconds: s.traffic_flush_interval_seconds,
  }),
  (form) => call('post', '/api/settings/system/traffic', { body: { ...form, udp_host: form.udp_host.trim() } }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="通过 Nginx 日志统计每个账号的流量。关闭后停止统计并解除因超流停用的账号，历史流量会保留。">
      <SystemSwitch setting="enable_traffic" title="采集流量" />
    </AppSection>
    <AppSection
      v-if="system.enable_traffic"
      title="日志接收"
      footer="Nginx 需要以 JSON 格式将 syslog 发送到这个地址。每台服务器的配额在服务器设置的「功能」里填写。"
    >
      <TextField v-model="state.form.udp_host" label="监听地址" placeholder="0.0.0.0" required />
      <NumberField v-model="state.form.udp_port" label="监听端口" :min="1" :max="65535" />
      <NumberField v-model="state.form.flush_interval_seconds" label="写入数据库间隔" unit="秒" :min="1" />
    </AppSection>
  </AppForm>
</template>
