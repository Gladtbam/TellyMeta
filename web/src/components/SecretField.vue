<script setup lang="ts">
import { useId } from 'vue'
import { useFieldError } from '@/lib/fieldError'

/** 后端以固定掩码代表“已配置且未修改”，原样提交即保留原值。 */
const MASK = '******'

const props = defineProps<{
  label: string
  /** 打开表单时是否已有值，用于提供撤销修改。 */
  configured: boolean
  placeholder?: string
  required?: boolean
}>()
const model = defineModel<string>({ required: true })

const id = useId()
const { error, onInvalid, clearError } = useFieldError()
</script>

<template>
  <div v-if="model === MASK" class="cell">
    <span class="cell__body">
      <span class="cell__title">{{ label }}</span>
      <span class="cell__subtitle">已配置，出于安全不显示原值</span>
    </span>
    <button type="button" class="text-button" :aria-label="`更换${label}`" @click="model = ''">更换</button>
  </div>
  <div v-else class="field">
    <label class="field__label" :for="id">{{ label }}</label>
    <span class="secret">
      <input
        :id="id"
        v-model="model"
        class="input"
        :class="{ 'is-invalid': error }"
        type="password"
        autocomplete="new-password"
        :placeholder="placeholder"
        :required="required"
        @input="clearError"
        @invalid="onInvalid"
      />
      <button v-if="props.configured" type="button" class="text-button" @click="model = MASK">保留原值</button>
    </span>
    <p v-if="error" class="field__error">{{ error }}</p>
    <p v-else-if="configured && !required" class="field__note">留空保存将清除已配置的密钥。</p>
  </div>
</template>

<style scoped>
.secret {
  display: flex;
  align-items: center;
  gap: 12px;
}

.text-button {
  flex: none;
}
</style>
