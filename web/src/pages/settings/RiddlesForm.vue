<script setup lang="ts">
import { computed, ref } from 'vue'
import { call, type ResponseOf } from '@/api/client'
import AppForm from '@/components/AppForm.vue'
import AppSection from '@/components/AppSection.vue'
import StateView from '@/components/StateView.vue'
import SwitchCell from '@/components/SwitchCell.vue'
import TextField from '@/components/TextField.vue'
import { showResult } from '@/lib/feedback'
import { useForm } from '@/lib/form'

const props = defineProps<{ bank: ResponseOf<'/api/settings/system/riddles', 'get'> }>()

const { builtin, ...initial } = props.bank
const state = useForm(initial, async (form) => {
  const { message } = await call('post', '/api/settings/system/riddles', { body: form })
  showResult(message, '已保存')
})

const splitLine = (line: string) => line.split(/[|｜]/).map((part) => part.trim())
/** 与后端 `parse_riddles` 的规则一致；数量与长度由后端检查。 */
function checkCustom(text: string): string {
  const bad = text.split('\n').findIndex((line) => {
    const [question, ...answers] = splitLine(line)
    return line.trim() && !(question && answers.some(Boolean))
  })
  return bad < 0 ? '' : `第 ${bad + 1} 行要写成：题目|答案`
}

const disabled = computed(() => new Set(state.form.disabled))
function setEnabled(question: string, isEnabled: boolean) {
  const others = state.form.disabled.filter((item) => item !== question)
  state.form.disabled = isEnabled ? others : [...others, question]
}

const search = ref('')
const found = computed(() => {
  const text = search.value.trim().toLowerCase()
  return builtin.filter((riddle) => [riddle.question, ...riddle.answers].join('\n').toLowerCase().includes(text))
})
const customCount = computed(
  () => new Set(state.form.custom.split('\n').map((line) => splitLine(line)[0]).filter(Boolean)).size,
)
</script>

<template>
  <AppForm :dirty="state.dirty" :saving="state.saving" @save="state.save()" @reset="state.reset()">
    <AppSection title="自己添加的题" footer="不添加也可以，自带的题足够使用。与自带题的题目相同时，以这里的答案为准。">
      <TextField
        v-model="state.form.custom"
        :label="customCount ? `共 ${customCount} 题` : '每行一题'"
        placeholder="例如：&#10;什么东西越洗越脏？|水|清水"
        note="写成：题目|答案|其他可接受的答案。第一个答案会在结束时公布，答案越短越容易答对。"
        :rows="6"
        :validate="checkCustom"
      />
    </AppSection>

    <AppSection
      title="自带的题"
      footer="优先出没出过的题，全部出过一轮后从最久没出的开始。更新程序后新增的题会自动加入。"
    >
      <SwitchCell
        v-model="state.form.use_builtin"
        title="使用自带的题"
        :subtitle="`共 ${builtin.length} 题${disabled.size ? `，停用了 ${disabled.size} 题` : ''}`"
      />
      <template v-if="state.form.use_builtin">
        <div class="field">
          <!-- 在表单内，按回车不应保存设置 -->
          <input
            v-model="search"
            class="input"
            type="search"
            placeholder="搜索题目或答案"
            aria-label="搜索题目或答案"
            autocomplete="off"
            enterkeyhint="search"
            @keydown.enter.prevent
          />
        </div>
        <StateView v-if="!found.length" empty="没有找到" />
        <SwitchCell
          v-for="riddle in found"
          :key="riddle.question"
          :model-value="!disabled.has(riddle.question)"
          :title="riddle.question"
          :subtitle="riddle.answers.join('、')"
          @update:model-value="setEnabled(riddle.question, $event)"
        />
      </template>
    </AppSection>
  </AppForm>
</template>
