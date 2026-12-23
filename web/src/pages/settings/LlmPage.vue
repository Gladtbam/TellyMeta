<script setup lang="ts">
import { call } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import NumberField from '@/components/NumberField.vue'
import SecretField from '@/components/SecretField.vue'
import SystemSwitch from '@/components/SystemSwitch.vue'
import TextField from '@/components/TextField.vue'
import { useSystem, useSystemForm } from '@/stores/settings'

const system = useSystem()
const state = useSystemForm(
  (s) => ({
    ai_base_url: s.ai_base_url,
    ai_api_key: s.ai_api_key_masked,
    ai_model: s.ai_model,
    ai_temperature: s.ai_temperature,
    ai_concurrency: s.ai_concurrency,
    ai_rpm: s.ai_rpm ?? null,
    ai_rpd: s.ai_rpd ?? null,
    ai_tpm: s.ai_tpm ?? null,
  }),
  (form) =>
    call('post', '/api/settings/system/llm', {
      body: {
        ...form,
        ai_base_url: form.ai_base_url.trim(),
        ai_api_key: form.ai_api_key.trim(),
        ai_model: form.ai_model.trim(),
      },
    }),
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection footer="为缺少中文的标题和简介生成翻译。每台媒体服务器还可以单独关闭。">
      <SystemSwitch setting="enable_llm_translate" title="翻译元数据" />
    </AppSection>
    <template v-if="system.enable_llm_translate">
      <AppSection title="接口">
        <TextField
          v-model="state.form.ai_base_url"
          type="url"
          label="接口地址"
          placeholder="https://api.openai.com/v1"
          required
        />
        <SecretField
          v-model="state.form.ai_api_key"
          label="API Key"
          :configured="Boolean(system.ai_api_key_masked)"
        />
        <TextField v-model="state.form.ai_model" label="模型" placeholder="gpt-4o-mini" required />
        <NumberField
          v-model="state.form.ai_temperature"
          label="Temperature"
          note="0–2，越低译文越稳定"
          :min="0"
          :max="2"
          step="any"
        />
      </AppSection>
      <AppSection title="调用限制" footer="按接口服务商的配额填写，留空表示不限。">
        <NumberField v-model="state.form.ai_concurrency" label="并发数" :min="1" />
        <NumberField v-model="state.form.ai_rpm" label="每分钟请求 (RPM)" :min="1" optional placeholder="不限" />
        <NumberField v-model="state.form.ai_rpd" label="每日请求 (RPD)" :min="1" optional placeholder="不限" />
        <NumberField v-model="state.form.ai_tpm" label="每分钟 Token (TPM)" :min="1" optional placeholder="不限" />
      </AppSection>
    </template>
  </AppForm>
</template>
