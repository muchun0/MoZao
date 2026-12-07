<template>
  <!-- R36 批注浮层：圈选正文后写一句意见，只改选中区间 -->
  <div v-if="show" class="anno" :style="style">
    <div class="anno-quote">「{{ quote.slice(0, 80) }}{{ quote.length > 80 ? '…' : '' }}」</div>
    <el-input v-model="text" type="textarea" :rows="2" maxlength="500" show-word-limit
              placeholder="写一句修改意见（只改选中这段）" @keydown.stop />
    <div class="anno-actions">
      <el-button size="small" @click="$emit('close')">取消</el-button>
      <el-button size="small" type="primary" :disabled="!text.trim()" @click="submit">
        提交批注
      </el-button>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'

const props = defineProps({
  show: { type: Boolean, default: false },
  x: { type: Number, default: 0 },
  y: { type: Number, default: 0 },
  quote: { type: String, default: '' },
})
const emit = defineEmits(['submit', 'close'])
const text = ref('')

watch(() => props.show, (v) => { if (v) text.value = '' })

const style = computed(() => {
  const w = 300
  const left = Math.min(Math.max(8, props.x - w / 2), window.innerWidth - w - 8)
  const top = Math.min(Math.max(8, props.y), window.innerHeight - 188)
  return { left: `${left}px`, top: `${top}px`, width: `${w}px` }
})

function submit() {
  const value = text.value.trim()
  if (!value) return
  emit('submit', value)
}
</script>

<style scoped>
.anno {
  position: fixed; z-index: 3200; display: flex; flex-direction: column; gap: 8px;
  padding: 10px; border-radius: 10px; background: var(--card);
  border: 1px solid var(--card-line); box-shadow: 0 8px 26px rgba(24,33,61,.24);
}
.anno-quote {
  font-family: var(--serif); font-size: 12px; color: var(--muted);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.anno-actions { display: flex; justify-content: flex-end; gap: 6px; }
</style>
