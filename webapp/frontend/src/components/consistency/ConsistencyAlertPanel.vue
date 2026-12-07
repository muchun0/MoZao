<template>
  <!-- R40 写作期一致性告警：只读投影 + 误报标记 + 轻量拒绝；不改编辑内核 -->
  <div class="panel cap">
    <header class="cap-head">
      <h4 class="title">一致性提醒</h4>
      <button class="mini" :disabled="loading" @click="reload">刷新</button>
    </header>

    <p v-if="error" class="err">{{ error }}</p>
    <p v-else-if="loading" class="hint">正在核对本章与前文…</p>

    <template v-else>
      <div v-if="data" class="stats">
        <span class="chip bad">严重 {{ data.levels.fatal || 0 }}</span>
        <span class="chip warn">重要 {{ data.levels.major || 0 }}</span>
        <span class="chip">已忽略 {{ data.ignored_count || 0 }}</span>
        <span v-if="data.false_positive_rate" class="chip">
          误报率 {{ Math.round(data.false_positive_rate * 100) }}%
        </span>
      </div>

      <p v-if="data?.unavailable?.length" class="hint">
        有 {{ data.unavailable.length }} 类记录暂时没读到，结果可能不完整（{{ unavailableText }}）。
      </p>

      <div class="filters">
        <button class="filter" :class="{ on: !includeMinor }" @click="setMinor(false)">只看要紧的</button>
        <button class="filter" :class="{ on: includeMinor }" @click="setMinor(true)">显示全部</button>
      </div>

      <p v-if="!items.length" class="empty">这一章暂时没有对不上的地方。</p>

      <article v-for="a in items" :key="a.aid" class="card alert" :class="a.level">
        <p class="card-title">
          <span class="chip" :class="levelMeta(a.level).cls">{{ levelMeta(a.level).label }}</span>
          <span class="chip">{{ a.kind_label }}</span>
          <span class="aid">{{ a.aid }}</span>
        </p>
        <p class="txt">{{ a.message }}</p>
        <p class="advice">{{ a.suggestion }}</p>

        <div class="actions">
          <button class="mini" :disabled="busy === a.aid" @click="toggleEvidence(a)">
            {{ evidenceMap[a.aid] ? '收起原文' : '查看两处原文' }}
          </button>
          <button class="mini" :disabled="busy === a.aid" @click="markRejected(a)">这段不要</button>
          <button class="mini ghost" :disabled="busy === a.aid" @click="ignore(a)">误报，忽略</button>
        </div>

        <div v-if="evidenceMap[a.aid]" class="evidence">
          <div class="side">
            <span class="lbl">本章位置</span>
            <p class="quote">
              {{ evidenceMap[a.aid].span?.quote || '本章原文片段没定位到，可能已被改写' }}
            </p>
            <button v-if="evidenceMap[a.aid].span?.ch" class="mini"
                    @click="jump(evidenceMap[a.aid].span.ch)">
              跳到第 {{ evidenceMap[a.aid].span.ch }} 章
            </button>
          </div>
          <div class="side">
            <span class="lbl">对照原文</span>
            <template v-if="evidenceMap[a.aid].evidence.length">
              <div v-for="(ev, i) in evidenceMap[a.aid].evidence" :key="i" class="ev-row">
                <p class="quote">{{ ev.quote }}</p>
                <button v-if="ev.ch" class="mini" @click="jump(ev.ch)">
                  第 {{ ev.ch }} 章
                </button>
                <span v-else class="chip">来自设定原文</span>
              </div>
            </template>
            <p v-else class="hint">这条记录没有留下可定位的原文。</p>
          </div>
        </div>
      </article>

      <section class="sec">
        <h5>改设定的影响面</h5>
        <div class="form-row">
          <input v-model.trim="impact.entity" class="ipt" placeholder="改了谁/哪件物品/哪条规则" />
          <input v-model.trim="impact.change" class="ipt" placeholder="改了什么（可留空）" />
          <button class="mini" :disabled="impact.loading || !impact.entity" @click="runImpact">
            {{ impact.loading ? '查询中…' : '查影响章节' }}
          </button>
        </div>
        <p v-if="impact.error" class="err">{{ impact.error }}</p>
        <template v-if="impact.result">
          <p class="hint">
            受影响：{{ chapterText(impact.result.affected_chapters) || '暂无已写章节' }}
          </p>
          <p v-if="impact.result.regenerate_from" class="hint">
            建议从第 {{ impact.result.regenerate_from }} 章起重写；重写会走既有的旧章确认门禁。
          </p>
          <div class="actions">
            <button v-if="impact.result.regenerate_from" class="mini"
                    @click="$emit('rewrite', impact.result.regenerate_from)">
              从第 {{ impact.result.regenerate_from }} 章起重写
            </button>
            <button v-for="ch in impact.result.affected_chapters.slice(0, 6)" :key="ch"
                    class="mini ghost" @click="jump(ch)">第 {{ ch }} 章</button>
          </div>
        </template>
      </section>

      <section v-if="memoryPreview" class="sec">
        <h5>记忆装配预览</h5>
        <div class="form-row">
          <input v-model.trim="memory.entity" class="ipt" placeholder="想确认的设定名（可留空）" />
          <button class="mini" :disabled="memory.loading" @click="runMemory">
            {{ memory.loading ? '读取中…' : '看本章记忆装配' }}
          </button>
        </div>
        <p v-if="memory.error" class="err">{{ memory.error }}</p>
        <template v-if="memory.result">
          <p class="hint">{{ memoryStatus(memory.result) }}</p>
          <p v-if="memory.result.reason" class="hint">{{ memory.result.reason }}</p>
          <details v-for="b in memory.result.blocks" :key="b.index" class="block">
            <summary>
              <span class="chip" :class="b.section === 'strong' ? 'warn' : ''">
                {{ b.section === 'strong' ? '强约束' : '普通' }}
              </span>
              {{ b.title }} <em>{{ b.chars }} 字</em>
            </summary>
            <p class="txt">{{ b.text }}</p>
          </details>
        </template>
      </section>
    </template>
  </div>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  getChapterAlerts, getAlertEvidence, ignoreAlert,
  getConsistencyImpact, getMemoryPreview, recordRejected,
} from '../../api/consistency'
import { errorDetail } from '../../utils/agentRun'

const props = defineProps({
  pid: { type: String, required: true },
  ch: { type: Number, default: 0 },
  memoryPreview: { type: Boolean, default: false },
})
const emit = defineEmits(['jump', 'rewrite'])

const LEVEL_META = {
  fatal: { label: '严重', cls: 'bad' },
  major: { label: '重要', cls: 'warn' },
  minor: { label: '轻微', cls: '' },
}

const loading = ref(false)
const error = ref('')
const data = ref(null)
const includeMinor = ref(false)
const busy = ref('')
const evidenceMap = reactive({})

const impact = reactive({ entity: '', change: '', loading: false, error: '', result: null })
const memory = reactive({ entity: '', loading: false, error: '', result: null })

const items = computed(() => data.value?.items || [])
const unavailableText = computed(() =>
  (data.value?.unavailable || []).map(x => x.reason).filter(Boolean).join('；'))

function levelMeta(level) {
  return LEVEL_META[level] || LEVEL_META.minor
}
function chapterText(list) {
  return (list || []).map(n => `第 ${n} 章`).join('、')
}
function jump(no) {
  if (Number(no) > 0) emit('jump', Number(no))
}

async function reload() {
  if (!props.ch) return
  loading.value = true
  error.value = ''
  try {
    data.value = await getChapterAlerts(props.pid, props.ch, { include_minor: includeMinor.value })
  } catch (e) {
    data.value = null
    error.value = errorDetail(e, '本章一致性提醒加载失败')
  } finally {
    loading.value = false
  }
}

function setMinor(value) {
  includeMinor.value = value
  reload()
}

async function toggleEvidence(a) {
  if (evidenceMap[a.aid]) {
    delete evidenceMap[a.aid]
    return
  }
  busy.value = a.aid
  try {
    evidenceMap[a.aid] = await getAlertEvidence(props.pid, a.aid)
  } catch (e) {
    ElMessage.error(errorDetail(e, '原文定位失败'))
  } finally {
    busy.value = ''
  }
}

async function ignore(a) {
  busy.value = a.aid
  try {
    await ignoreAlert(props.pid, a.aid, { reason: '作者标记误报' })
    ElMessage.success('已记为误报，复检不再提示')
    await reload()
  } catch (e) {
    ElMessage.error(errorDetail(e, '标记失败'))
  } finally {
    busy.value = ''
  }
}

async function markRejected(a) {
  const sample = evidenceMap[a.aid]?.span?.quote || a.message
  let reason = ''
  try {
    const r = await ElMessageBox.prompt('这条写法哪里不要？可留空', '加入拒绝清单', {
      confirmButtonText: '加入', cancelButtonText: '取消', inputPlaceholder: '例如：太俗套 / 不像这个人说话',
    })
    reason = r.value || ''
  } catch {
    return
  }
  busy.value = a.aid
  try {
    await recordRejected(props.pid, props.ch, { original: sample, reason, kind: a.kind })
    ElMessage.success('已加入拒绝清单，同章后续生成会先避开这类写法')
  } catch (e) {
    ElMessage.error(errorDetail(e, '加入拒绝清单失败'))
  } finally {
    busy.value = ''
  }
}

async function runImpact() {
  impact.loading = true
  impact.error = ''
  impact.result = null
  try {
    impact.result = await getConsistencyImpact(props.pid, {
      entity: impact.entity, change: impact.change, from_ch: props.ch,
    })
  } catch (e) {
    impact.error = errorDetail(e, '影响面查询失败')
  } finally {
    impact.loading = false
  }
}

async function runMemory() {
  memory.loading = true
  memory.error = ''
  memory.result = null
  try {
    memory.result = await getMemoryPreview(props.pid, props.ch, { entity: memory.entity })
  } catch (e) {
    memory.error = errorDetail(e, '记忆预览失败')
  } finally {
    memory.loading = false
  }
}

function memoryStatus(result) {
  if (!result?.available) return '下一章暂时装配不到设定内容。'
  if (result.status === 'next') return `第 ${result.ch} 章即将使用这份记忆装配，共 ${result.block_count} 块。`
  return `这是第 ${result.ch} 章的当前装配预览（该章已写过，仅供参考）。`
}

watch(() => [props.pid, props.ch], () => {
  data.value = null
  Object.keys(evidenceMap).forEach(k => delete evidenceMap[k])
  reload()
}, { immediate: true })
</script>

<style scoped>
.cap { display: flex; flex-direction: column; gap: 8px; }
.cap-head { display: flex; align-items: center; gap: 8px; }
.title { margin: 0; font-family: var(--serif); font-size: 14px; color: var(--ink); }
.cap-head .mini { margin-left: auto; }
.stats, .filters, .actions { display: flex; flex-wrap: wrap; gap: 5px; }
.card.alert { border-left: 3px solid var(--card-line); }
.card.alert.fatal { border-left-color: var(--danger); }
.card.alert.major { border-left-color: var(--gold-deep); }
.aid { margin-left: auto; font-size: 10px; color: var(--muted); font-variant-numeric: tabular-nums; }
.txt { margin: 4px 0 0; font-size: 12px; line-height: 1.7; color: var(--ink-soft); white-space: pre-wrap; }
.advice { margin: 4px 0 0; font-size: 12px; line-height: 1.7; color: var(--muted); }
.mini {
  border: 1px solid var(--card-line); border-radius: 8px; background: var(--paper);
  color: var(--indigo); font-size: 11px; padding: 3px 8px; cursor: pointer;
}
.mini:disabled { opacity: .5; cursor: default; }
.mini.ghost { color: var(--muted); }
.evidence {
  display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px;
  border-top: 1px dashed var(--card-line); padding-top: 8px;
}
.side { min-width: 0; }
.lbl { font-size: 11px; color: var(--indigo); }
.quote {
  margin: 3px 0; padding: 6px 8px; border-radius: 8px; background: var(--indigo-soft);
  font-size: 11px; line-height: 1.7; color: var(--ink-soft); word-break: break-word;
}
.ev-row { margin-bottom: 5px; }
.form-row { display: flex; flex-wrap: wrap; gap: 5px; }
.ipt {
  flex: 1 1 120px; min-width: 0; border: 1px solid var(--card-line); border-radius: 8px;
  background: var(--paper); padding: 5px 8px; font-size: 12px; color: var(--ink);
}
.block { border-bottom: 1px dashed var(--card-line); padding: 5px 0; }
.block summary {
  display: flex; align-items: center; gap: 5px; cursor: pointer;
  font-family: var(--serif); font-size: 12px; color: var(--ink-soft);
}
.block summary em { margin-left: auto; font-style: normal; color: var(--muted); font-size: 11px; }
</style>
