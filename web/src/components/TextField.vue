<script setup lang="ts">
import { ref, useId, watchPostEffect } from 'vue'
import { useFieldError } from '@/lib/fieldError'

const props = defineProps<{
  label: string
  note?: string
  type?: 'text' | 'url' | 'time' | 'datetime-local'
  placeholder?: string
  required?: boolean
  /** 标签与输入框同行，适合时间等短内容。 */
  inline?: boolean
  /** 传入行数时使用多行输入框。 */
  rows?: number
  code?: boolean
  /** 返回错误文案表示校验不通过，空字符串表示通过。 */
  validate?: (value: string) => string
}>()
const model = defineModel<string>({ required: true })

const id = useId()
const { error, onInvalid, clearError } = useFieldError()

const control = ref<HTMLInputElement | HTMLTextAreaElement | null>(null)
watchPostEffect(() => {
  control.value?.setCustomValidity(props.validate?.(model.value) ?? '')
})

/** 在光标处插入文字，插入后可以继续输入。 */
function insert(text: string) {
  const input = control.value
  if (!input) return
  input.setRangeText(text, input.selectionStart ?? 0, input.selectionEnd ?? 0, 'end')
  model.value = input.value
  clearError()
  input.focus()
}
defineExpose({ insert })
</script>

<template>
  <div class="field" :class="{ 'field--inline': inline }">
    <label class="field__label" :for="id">{{ label }}</label>
    <span class="field__control">
      <textarea
        v-if="rows"
        :id="id"
        ref="control"
        v-model="model"
        class="input"
        :class="{ 'is-invalid': error, code }"
        :rows="rows"
        :placeholder="placeholder"
        :required="required"
        :spellcheck="!code"
        :autocapitalize="code ? 'off' : undefined"
        @input="clearError"
        @invalid="onInvalid"
      />
      <input
        v-else
        :id="id"
        ref="control"
        v-model="model"
        class="input"
        :class="{ 'is-invalid': error, code }"
        :type="type ?? 'text'"
        :placeholder="placeholder"
        :required="required"
        autocomplete="off"
        autocapitalize="off"
        :autocorrect="code ? 'off' : undefined"
        :spellcheck="!code"
        @input="clearError"
        @invalid="onInvalid"
      />
    </span>
    <p v-if="error" class="field__error">{{ error }}</p>
    <p v-else-if="note || $slots.note" class="field__note"><slot name="note">{{ note }}</slot></p>
  </div>
</template>

<style scoped>
.code {
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 1rem;
}
</style>
