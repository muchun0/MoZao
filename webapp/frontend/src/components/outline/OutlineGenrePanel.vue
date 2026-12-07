<template>
  <!-- 开关关闭时后端返回 404，整个面板不渲染 -->
  <div v-if="enabled" class="genre-panel">
    <el-card class="genre-card">
      <template #header>
        <div class="panel-head">
          <b>体裁结构与节奏</b>
          <span class="muted">模板决定大纲节拍；节奏带复用现有 key_nodes / emotion_curve 数据</span>
        </div>
      </template>

      <div class="template-row">
        <span class="label">结构模板</span>
        <el-select v-model="selected" size="small" style="width: 220px" placeholder="选择模板">
          <el-option v-for="t in templates" :key="t.id" :label="t.label + (t.recommended ? '（推荐）' : '')" :value="t.id" />
        </el-select>
        <el-tag v-if="currentTemplate?.applies_to?.length" size="small" effect="plain">
          {{ currentTemplate.applies_to.join(' / ') }}
        </el-tag>
        <el-button size="small" type="primary" :loading="generating" :disabled="!selected" @click="generateWithTemplate">
          用此模板生成大纲
        </el-button>
      </div>
      <div v-if="currentTemplate" class="beat-row">
        <el-tag v-for="b in currentTemplate.beats" :key="b.vol" size="small" effect="plain" class="beat-tag">
          第{{ b.vol }}卷 {{ b.name }}（{{ Math.round(b.ratio * 100) }}%·{{ b.function }}）
        </el-tag>
        <span v-if="currentTemplate.guidance" class="muted beat-guide">{{ currentTemplate.guidance }}</span>
      </div>

      <div v-if="pacing && pacing.chapters.length" class="pacing-wrap">
        <div class="pacing-title">
          <b>节奏带</b>
          <span class="muted">柱高=情绪强度；红色斜纹=连续无爽点区间；H=钩子；埋/收=伏笔</span>
        </div>
        <div class="pacing-band">
          <div v-for="ch in pacing.chapters" :key="ch.no" class="band-col"
               :class="{ 'band-gap': inGap(ch.no) }"
               :title="bandTitle(ch)" @click="jumpToChapter(ch.no)">
            <div class="band-bar" :style="{ height: barHeight(ch), background: barColor(ch) }"></div>
            <span v-if="ch.hook" class="band-hook">H</span>
            <span v-if="ch.foreshadow.planted" class="fs-mark">埋</span>
            <span v-if="ch.foreshadow.revealed" class="fs-mark reveal">收</span>
            <span class="band-no">{{ ch.no }}</span>
          </div>
        </div>
        <div v-if="pacing.gaps.length" class="gap-list">
          <span v-for="g in pacing.gaps" :key="g.from + '-' + g.to" class="gap-chip" @click="jumpToChapter(g.from)">
            {{ g.reason }}
          </span>
        </div>
        <div v-if="pacing.warning" class="warn-text">{{ pacing.warning }}</div>
      </div>
      <div v-else class="muted empty-pacing">暂无节奏数据：生成大纲后自动出现节奏带</div>

      <div v-if="lintEnabled" class="lint-block">
        <div class="lint-head">
          <b>大纲结构校验</b>
          <el-button size="small" :loading="linting" @click="doLint">开始校验</el-button>
          <span v-if="lint" class="muted">已发现问题 {{ lint.total }} 条（结果绑定当前大纲版本）</span>
        </div>
        <div v-if="lint && !lint.semantic_reviewed" class="warn-text">
          {{ lint.semantic_skipped ? '本次仅做规则校验（规则已定位足够问题或未配置模型）' : ('未做语义审读：' + (lint.semantic_error || '模型不可用')) }}
        </div>
        <div v-if="lint && !lint.issues.length" class="ok-text">未发现结构问题</div>
        <div class="lint-list">
          <div v-for="issue in (lint?.issues || [])" :key="issue.iid" class="lint-item" :class="{ ignored: issue.ignored }">
            <div class="lint-line">
              <el-tag size="small" :type="issue.level === '错误' ? 'danger' : (issue.level === '提醒' ? 'warning' : 'info')">
                {{ issue.level }}
              </el-tag>
              <span class="lint-ch" @click="jumpToIssue(issue)">{{ issue.ch ? ('第' + issue.ch + '章') : '全书' }}</span>
              <span class="lint-kind">{{ kindLabel(issue.kind) }}</span>
              <span v-if="issue.ignored" class="ignored-tag">已忽略{{ issue.ignore_reason ? '：' + issue.ignore_reason : '' }}</span>
            </div>
            <div class="lint-msg">{{ issue.message }}</div>
            <div v-if="issue.suggestion" class="lint-sug">修正方向：{{ issue.suggestion }}</div>
            <div class="lint-actions">
              <el-button size="small" link type="primary" @click="jumpToIssue(issue)">定位</el-button>
              <el-button v-if="!issue.ignored" size="small" link @click="ignoreIssue(issue)">忽略</el-button>
              <el-button size="small" link type="primary" :loading="applying === issue.iid" @click="applyIssue(issue)">生成候选</el-button>
            </div>
          </div>
        </div>
        <div class="candidate-hint muted">「生成候选」只写入大纲候选区，不会覆盖当前大纲。</div>
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  getOutlineTemplates, getOutlinePacing, runOutlineLint,
  ignoreOutlineIssue, applyOutlineIssue,
} from '../../api/novel'
import { getStatus } from '../../api/project'
import { runAgent, errorDetail } from '../../utils/agentRunClient'

const props = defineProps({
  pid: { type: String, required: true },
})
const emit = defineEmits(['refresh'])

const enabled = ref(false)
const lintEnabled = ref(false)
const templates = ref([])
const selected = ref('')
const pacing = ref(null)
const lint = ref(null)
const generating = ref(false)
const linting = ref(false)
const applying = ref('')

const currentTemplate = computed(() => templates.value.find(t => t.id === selected.value) || null)

async function loadTemplates() {
  try {
    const r = await getOutlineTemplates(props.pid)
    templates.value = r?.templates || []
    selected.value = r?.recommended || templates.value[0]?.id || ''
    lintEnabled.value = !!r?.lint_enabled
    enabled.value = templates.value.length > 0
  } catch (e) {
    // 开关关闭（404）或接口异常：整块隐藏，不影响现有大纲页
    enabled.value = false
  }
}

async function loadPacing() {
  if (!enabled.value) return
  try {
    pacing.value = await getOutlinePacing(props.pid, {})
  } catch (e) {
    pacing.value = null
  }
}

onMounted(async () => {
  await loadTemplates()
  await loadPacing()
})

async function generateWithTemplate() {
  if (!selected.value) return
  generating.value = true
  try {
    await runAgent(props.pid, {
      agent: 'architect.outline',
      params: {},
      outline_template: selected.value,
    })
    ElMessage.success('已按所选模板开始生成大纲，完成后自动刷新')
    await pollUntilDone()
    await loadPacing()
    emit('refresh')
  } catch (e) {
    ElMessage.error(errorDetail(e, '生成失败'))
  } finally {
    generating.value = false
  }
}

async function pollUntilDone() {
  // 生成线程在后台跑：轮询项目状态，结束或停止后返回（最多 15 分钟）
  const deadline = Date.now() + 15 * 60 * 1000
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 2000))
    try {
      const s = await getStatus(props.pid)
      if (!s?.running) return s
    } catch (e) { /* 轮询失败继续重试，直到超时 */ }
  }
}

async function doLint() {
  linting.value = true
  try {
    lint.value = await runOutlineLint(props.pid, {})
  } catch (e) {
    if (e?.response?.status === 404) lintEnabled.value = false
    else ElMessage.error(errorDetail(e, '校验失败'))
  } finally {
    linting.value = false
  }
}

async function ignoreIssue(issue) {
  try {
    const { value } = await ElMessageBox.prompt('请填写忽略原因（最多 500 字）', '忽略该问题', {
      inputType: 'textarea',
      inputValidator: v => (String(v || '').trim().length <= 500) || '不能超过 500 字',
    })
    await ignoreOutlineIssue(props.pid, issue.iid, { reason: String(value || '').trim() })
    issue.ignored = true
    issue.ignore_reason = String(value || '').trim()
    ElMessage.success('已忽略，本次大纲版本内不再提示')
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(errorDetail(e, '忽略失败'))
  }
}

async function applyIssue(issue) {
  applying.value = issue.iid
  try {
    const r = await applyOutlineIssue(props.pid, issue.iid)
    ElMessage.success(r?.message || '已生成候选，请在大纲候选区采用')
  } catch (e) {
    ElMessage.error(errorDetail(e, '候选生成失败'))
  } finally {
    applying.value = ''
  }
}

function jumpToIssue(issue) {
  if (!issue.ch) return
  jumpToChapter(issue.ch)
}

function jumpToChapter(no) {
  const el = document.querySelector(`.ol-card[data-no="${no}"]`)
  if (!el) return
  el.scrollIntoView({ behavior: 'smooth', block: 'center' })
  el.classList.add('r38-flash')
  setTimeout(() => el.classList.remove('r38-flash'), 1600)
}

function inGap(no) {
  return (pacing.value?.gaps || []).some(g => no >= g.from && no <= g.to)
}

function bandHeight(ch) {
  return `${Math.max(8, Math.min(100, Number(ch.intensity || 0) * 20))}%`
}

function bandColor(ch) {
  const map = { '爽点': '#f56c6c', '虐点': '#909399', '悬念': '#e6a23c', '笑点': '#67c23a', '平淡': '#c0c4cc' }
  return map[ch.emotion] || '#c0c4cc'
}

function bandTitle(ch) {
  const parts = [`第${ch.no}章`, `情绪：${ch.emotion}（强度 ${ch.intensity}）`]
  if (ch.payoff_score) parts.push('爽点')
  if (ch.hook) parts.push('章末钩子')
  if (ch.foreshadow.planted) parts.push(`埋设伏笔 ${ch.foreshadow.planted}`)
  if (ch.foreshadow.revealed) parts.push(`回收伏笔 ${ch.foreshadow.revealed}`)
  return parts.join('｜')
}

function kindLabel(kind) {
  const map = {
    volume_order: '分卷时间序', key_node_range: '关键节点越界',
    function_repeat: '章功能重复', foreshadow_unresolved: '伏笔未收',
    semantic: '语义审读', motivation: '人物动机', world_conflict: '世界观冲突',
  }
  return map[kind] || kind
}
</script>

<style scoped>
.genre-panel { margin-top: 14px; }
.panel-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.muted { color: #909399; font-size: 12px; }
.template-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.label { font-size: 13px; color: #606266; }
.beat-row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; align-items: center; }
.beat-tag { margin: 2px 0; }
.beat-guide { width: 100%; }
.pacing-wrap { margin-top: 14px; }
.pacing-title { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
.pacing-band { display: flex; align-items: flex-end; gap: 3px; height: 110px; overflow-x: auto; padding: 6px 4px 0; background: #fafbfc; border: 1px solid #ebeef5; border-radius: 6px; }
.band-col { position: relative; min-width: 22px; flex: 1 0 22px; height: 100%; display: flex; flex-direction: column; justify-content: flex-end; align-items: center; cursor: pointer; border-radius: 3px; }
.band-col:hover { background: rgba(64, 158, 255, .08); }
.band-gap { background: repeating-linear-gradient(45deg, rgba(245, 108, 108, .16), rgba(245, 108, 108, .16) 4px, transparent 4px, transparent 8px); }
.band-bar { width: 70%; border-radius: 3px 3px 0 0; min-height: 6px; }
.band-no { font-size: 10px; color: #909399; line-height: 16px; }
.band-hook { position: absolute; top: 2px; font-size: 10px; color: #409eff; font-weight: 700; }
.fs-mark { position: absolute; top: 16px; font-size: 9px; color: #e6a23c; background: #fff; border-radius: 2px; padding: 0 1px; }
.fs-mark.reveal { top: 28px; color: #67c23a; }
.gap-list { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
.gap-chip { font-size: 12px; color: #f56c6c; background: rgba(245, 108, 108, .1); border: 1px solid rgba(245, 108, 108, .3); border-radius: 10px; padding: 2px 8px; cursor: pointer; }
.empty-pacing { margin-top: 12px; }
.warn-text { color: #e6a23c; font-size: 12px; margin-top: 8px; }
.ok-text { color: #67c23a; font-size: 13px; margin-top: 8px; }
.lint-block { margin-top: 16px; border-top: 1px dashed #ebeef5; padding-top: 12px; }
.lint-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.lint-list { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.lint-item { border: 1px solid #ebeef5; border-radius: 6px; padding: 8px 10px; background: #fff; }
.lint-item.ignored { opacity: .55; background: #fafafa; }
.lint-line { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.lint-ch { font-size: 13px; color: #409eff; cursor: pointer; }
.lint-kind { font-size: 12px; color: #909399; }
.ignored-tag { font-size: 12px; color: #909399; }
.lint-msg { font-size: 13px; color: #303133; margin-top: 6px; line-height: 1.5; }
.lint-sug { font-size: 12px; color: #606266; margin-top: 4px; line-height: 1.5; }
.lint-actions { display: flex; align-items: center; gap: 6px; margin-top: 6px; }
.candidate-hint { margin-top: 8px; }
:global(.r38-flash) { box-shadow: 0 0 0 2px #409eff !important; transition: box-shadow .2s; }
</style>
