<script setup lang="ts">
import { onBeforeUnmount, useId } from 'vue'
import { useFieldError } from '@/lib/fieldError'

const props = withDefaults(
  defineProps<{
    label: string
    note?: string
    unit?: string
    min?: number
    max?: number
    /** 缺省仅接受整数；小数字段传 `any` 或具体步长。 */
    step?: number | 'any'
    /** 允许留空，值为 null。 */
    optional?: boolean
    placeholder?: string
  }>(),
  { step: 1 },
)
const model = defineModel<number | null>({ required: true })

const id = useId()
const { error, onInvalid, clearError } = useFieldError()

function onInput(event: Event) {
  clearError()
  const value = (event.target as HTMLInputElement).valueAsNumber
  model.value = Number.isNaN(value) ? null : value
  if (model.value !== null) lastValue = model.value
}
// 清空后又被隐藏时不会再提示「请填写此项」，恢复之前的值以免无法保存
let lastValue = model.value
onBeforeUnmount(() => {
  if (model.value === null && !props.optional) model.value = lastValue
})

const allowsNegative = props.min === undefined || props.min < 0
const inputMode = allowsNegative ? undefined : props.step === 1 ? 'numeric' : 'decimal'
</script>

<template>
  <div class="field field--inline">
    <label class="field__label" :for="id">{{ label }}</label>
    <span class="field__control">
      <input
        :id="id"
        class="input number"
        :class="{ 'is-invalid': error }"
        type="number"
        :inputmode="inputMode"
        :value="model ?? ''"
        :min="min"
        :max="max"
        :step="step"
        :required="!optional"
        :placeholder="placeholder"
        :aria-describedby="error || note ? `${id}-note` : undefined"
        :aria-invalid="Boolean(error)"
        @input="onInput"
        @invalid="onInvalid"
      />
      <span v-if="unit" class="field__unit">{{ unit }}</span>
    </span>
    <p v-if="error" :id="`${id}-note`" class="field__error">{{ error }}</p>
    <p v-else-if="note" :id="`${id}-note`" class="field__note">{{ note }}</p>
  </div>
</template>

<style scoped>
.number {
  width: 7rem;
  text-align: right;
  font-variant-numeric: tabular-nums;
  appearance: textfield;
}

.number::-webkit-inner-spin-button {
  appearance: none;
}
</style>
