<template>
  <!-- R36 建议抽屉：三档润色 + 逐条接受/退回 + 一次应用写 1 版 -->
  <el-drawer :model-value="modelValue" title="分层润色 · 批注核销" size="440px"
             append-to-body :before-close="onBeforeClose"
             @update:model-value="$emit('update:modelValue', $event)">
    <div class="pd">
      <div class="pd-head">
        <el-radio-group v-model="tier" size="small">
          <el-radio-button value="L1">L1 纠错</el-radio-button>
          <el-radio-button value="L2">L2 表达</el-radio-button>
          <el-radio-button value="L3">L3 风格</el-radio-button>
        </el-radio-group>
        <el-button type="primary" size="small" :loading="loading" @click="run()">
          开始润色
        </el-button>
      </div>
      <p v-if="selectionText" class="pd-scope">选区：{{ selectionText.slice(0, 80) }}</p>
      <p v-if="instruction" class="pd-inst">批注：{{ instruction }}</p>
      <el-alert v-if="degraded" type="warning" :closable="false" show-icon
                title="模型未返回有效建议，仅展示规则层结果；可尝试整章润色" />
      <div v-if="sessionId" class="pd-counts">
        待处理 {{ counts.pending }} · 已接受 {{ counts.accepted }} · 已退回 {{ counts.rejected }}
      </div>
      <div class="pd-items">
        <div v-for="it in items" :key="it.iid" class="pd-item"
             :class="{ 'out': it.out_of_tier, done: it.status !== 'pending' }">
          <div class="pd-row">
            <el-tag size="small" :type="tagType(it)">{{ kindLabel(it) }}</el-tag>
            <span class="pd-reason">{{ it.reason }}</span>
          </div>
          <div class="pd-diff">
            <span class="old">{{ it.original }}</span>
            <span class="arrow">→</span>
            <span class="new">{{ it.suggested }}</span>
          </div>
          <div v-if="it.out_of_tier" class="pd-warn">
            越界改动：{{ it.tier_note || '可能超出当前档位，请确认后接受' }}
          </div>
          <div v-if="sessionId && it.status === 'pending'" class="pd-actions">
            <el-button size="small" type="primary" link @click="accept(it)">接受</el-button>
            <el-button size="small" link @click="reject(it)">退回</el-button>
            <el-button size="small" link @click="$emit('focus-span', it.span)">定位</el-button>
          </div>
          <div v-else-if="sessionId" class="pd-status">{{ statusLabel(it.status) }}</div>
          <div v-else class="pd-status">只读规则建议</div>
        </div>
        <el-empty v-if="!items.length && !loading" description="暂无建议" />
      </div>

      <div v-if="report" class="pd-report">
        <h4>AI 痕迹报告（{{ report.ai_taste.score }} 分）</h4>
        <p v-for="(h, i) in report.ai_taste.items" :key="'ai' + i">{{ h.detail }}</p>
        <p v-if="!report.ai_taste.items.length" class="pd-muted">未发现明显段落级 AI 痕迹</p>
        <h4>重复片段</h4>
        <p v-for="(h, i) in report.repetition.items" :key="'rp' + i">{{ h.detail }}</p>
        <p v-if="!report.repetition.items.length" class="pd-muted">未发现同句复读</p>
      </div>
    </div>
    <template #footer>
      <div class="pd-footer">
        <el-button size="small" @click="runRules">规则检查</el-button>
        <el-button size="small" @click="loadReport">AI 痕迹报告</el-button>
        <el-button size="small" :disabled="!rulePending" @click="acceptAllRules">全部接受规则类</el-button>
        <el-button type="primary" size="small" :loading="applying" :disabled="!acceptedCount"
                   @click="apply">应用（写 1 版）</el-button>
      </div>
    </template>
  </el-drawer>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  acceptPolishItem, applyPolish, checkPolishRules, createPolish,
  getPolishReport, rejectPolishItem,
} from '../../api/polish'
import { errorDetail } from '../../utils/agentRun'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  pid: { type: String, required: true },
  chapterNo: { type: Number, default: 0 },
  scope: { type: Object, default: null },
  instruction: { type: String, default: '' },
  selectionText: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'applied', 'focus-span'])

const tier = ref('L2')
const items = ref([])
const sessionId = ref('')
const counts = ref({ pending: 0, accepted: 0, rejected: 0, ignored: 0 })
const degraded = ref(false)
const loading = ref(false)
const applying = ref(false)
const report = ref(null)

const acceptedCount = computed(() => counts.value.accepted || 0)
const rulePending = computed(() => !!sessionId.value
  && items.value.some(it => it.kind === 'rule' && it.status === 'pending'))

function kindLabel(it) {
  return { rule: '规则', correction: '纠错', expression: '表达', style: '风格',
    compress: '压缩', expand: '扩写' }[it.kind] || it.kind
}
function tagType(it) {
  if (it.kind === 'rule') return 'info'
  if (it.kind === 'correction') return 'success'
  if (it.kind === 'style') return 'danger'
  if (it.out_of_tier) return 'danger'
  return 'warning'
}
function statusLabel(status) {
  return { accepted: '已接受', rejected: '已退回', ignored: '已忽略' }[status] || status
}

/** 父组件可调用：直接以指定档位/选区/批注发起一轮润色。 */
async function run(payload = {}) {
  if (!props.chapterNo) { ElMessage.warning('请先选择章节'); return }
  loading.value = true
  report.value = null
  try {
    const scope = payload.scope !== undefined ? payload.scope : props.scope
    const instruction = payload.instruction !== undefined ? payload.instruction : props.instruction
    const res = await createPolish(props.pid, props.chapterNo, {
      tier: payload.tier || tier.value, scope: scope || undefined, instruction: instruction || '',
    })
    sessionId.value = res.session_id || ''
    items.value = res.items || []
    counts.value = res.counts || {}
    degraded.value = !!res.degraded
  } catch (e) {
    ElMessage.error(errorDetail(e, '润色失败'))
  } finally {
    loading.value = false
  }
}

async function accept(it) {
  try {
    const res = await acceptPolishItem(props.pid, sessionId.value, it.iid)
    it.status = 'accepted'
    counts.value = res.counts || counts.value
  } catch (e) {
    ElMessage.error(errorDetail(e, '接受失败'))
  }
}

async function reject(it) {
  try {
    const res = await rejectPolishItem(props.pid, sessionId.value, it.iid, '作者退回')
    it.status = 'rejected'
    counts.value = res.counts || counts.value
  } catch (e) {
    ElMessage.error(errorDetail(e, '退回失败'))
  }
}

async function acceptAllRules() {
  for (const it of items.value) {
    if (it.kind === 'rule' && it.status === 'pending') await accept(it)
  }
}

async function apply() {
  if (!sessionId.value) return false
  applying.value = true
  try {
    const res = await applyPolish(props.pid, sessionId.value)
    emit('applied', res)
    emit('update:modelValue', false)
    ElMessage.success(`已应用为 v${res.applied_version}`)
    return true
  } catch (e) {
    ElMessage.error(errorDetail(e, '应用失败'))
    return false
  } finally {
    applying.value = false
  }
}

async function onBeforeClose(done) {
  if (sessionId.value && acceptedCount.value > 0) {
    const ok = await apply()
    if (!ok) return // 应用失败不关闭，避免会话进入无法重开的活跃态
  }
  done()
}

async function runRules() {
  if (!props.chapterNo) return
  loading.value = true
  try {
    const res = await checkPolishRules(props.pid, props.chapterNo, {})
    sessionId.value = ''
    counts.value = {}
    degraded.value = false
    items.value = (res.items || []).map(it => ({ ...it, status: 'pending' }))
    ElMessage.success(`规则检查完成：${res.count} 条（${res.elapsed_ms} ms，零模型调用）`)
  } catch (e) {
    ElMessage.error(errorDetail(e, '规则检查失败'))
  } finally {
    loading.value = false
  }
}

async function loadReport() {
  if (!props.chapterNo) return
  try {
    report.value = await getPolishReport(props.pid, props.chapterNo)
  } catch (e) {
    ElMessage.error(errorDetail(e, '报告加载失败'))
  }
}

defineExpose({ run })
</script>

<style scoped>
.pd { display: flex; flex-direction: column; gap: 10px; }
.pd-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.pd-scope, .pd-inst { margin: 0; font-size: 12px; color: var(--muted); }
.pd-counts { font-size: 12px; color: var(--indigo); }
.pd-items { display: flex; flex-direction: column; gap: 8px; max-height: 52vh; overflow: auto; }
.pd-item { border: 1px solid var(--card-line); border-radius: 8px; padding: 8px 10px; background: var(--card); }
.pd-item.out { border-color: #e6a23c; }
.pd-item.done { opacity: .72; }
.pd-row { display: flex; align-items: center; gap: 8px; }
.pd-reason { font-size: 12px; color: var(--muted); }
.pd-diff { margin-top: 6px; font-family: var(--serif); font-size: 14px; line-height: 1.7; }
.pd-diff .old { color: #b3453b; text-decoration: line-through; }
.pd-diff .arrow { margin: 0 6px; color: var(--muted); }
.pd-diff .new { color: #2f7d4f; }
.pd-warn { margin-top: 4px; font-size: 12px; color: #b26a00; }
.pd-actions { margin-top: 6px; display: flex; gap: 6px; }
.pd-status { margin-top: 6px; font-size: 12px; color: var(--muted); }
.pd-report h4 { margin: 10px 0 4px; font-size: 13px; }
.pd-report p { margin: 2px 0; font-size: 12px; color: var(--ink); }
.pd-muted { color: var(--muted); }
.pd-footer { display: flex; flex-wrap: wrap; gap: 6px; justify-content: flex-end; }
</style>
