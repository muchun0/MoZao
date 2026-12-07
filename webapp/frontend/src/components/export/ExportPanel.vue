<template>
  <div class="ep">
    <header class="ep-head">
      <div class="ep-title">发布导出与复盘</div>
      <p class="ep-hint">导出全程只读、不计费；检查结果仅作自查，不等于平台审核。</p>
    </header>

    <!-- 预设与发布包（开关 export_preset） -->
    <section v-if="presetEnabled" class="ep-card">
      <h3>平台版式预设</h3>
      <div class="ep-row">
        <el-select v-model="presetId" size="small" style="width: 260px" placeholder="选择导出预设">
          <el-option v-for="p in presets" :key="p.id" :label="`${p.name}${p.builtin ? '（内置）' : ''}`" :value="p.id" />
        </el-select>
        <span class="ep-muted">同一本书切换预设，成稿副本的版式随之变化，正文内容不变。</span>
      </div>

      <div class="ep-actions">
        <el-checkbox v-if="sourcesEnabled" v-model="includeSources" size="small">
          附带来源清单（公开资料/授权/拆书参考）
        </el-checkbox>
        <el-button size="small" :loading="checking" @click="doCheck">导出前检查</el-button>
        <el-button size="small" type="primary" :loading="exporting" @click="doExport">生成发布包（四格式）</el-button>
      </div>

      <div v-if="checkResult" class="ep-check">
        <div class="ep-summary">
          共检出 <b>{{ checkResult.all_count }}</b> 项，已忽略 {{ checkResult.ignored_count }} 项，剩余
          <b :class="{ danger: checkResult.issues.length }">{{ checkResult.issues.length }}</b> 项。
        </div>
        <el-table v-if="checkResult.issues.length" :data="checkResult.issues" size="small" max-height="260">
          <el-table-column label="章" width="70">
            <template #default="{ row }">第{{ row.chapter_no }}章</template>
          </el-table-column>
          <el-table-column prop="title" label="标题" min-width="120" show-overflow-tooltip />
          <el-table-column label="问题" min-width="220" show-overflow-tooltip>
            <template #default="{ row }">{{ typeLabel(row.type) }}：{{ row.detail }}</template>
          </el-table-column>
          <el-table-column label="操作" width="90">
            <template #default="{ row }">
              <el-button link size="small" @click="ignoreIssue(row)">忽略</el-button>
            </template>
          </el-table-column>
        </el-table>
        <p v-else class="ep-ok">未发现需要处理的问题，可直接生成发布包。</p>
        <p v-if="ignored.length" class="ep-muted">已忽略 {{ ignored.length }} 项（原因随导出记录保存）。</p>
      </div>
    </section>

    <!-- 复盘曲线（开关 export_review） -->
    <section v-if="reviewEnabled" class="ep-card">
      <h3>章节表现复盘</h3>
      <div class="ep-row">
        <el-upload :auto-upload="false" :limit="1" accept=".csv" :on-change="onFileChange"
                   :on-remove="() => (csvFile = null)" drag class="ep-upload">
          <div class="ep-upload-tip">拖拽或点击上传平台数据 CSV（≤2MB，UTF-8/GBK）</div>
        </el-upload>
        <el-button size="small" :loading="importing" :disabled="!csvFile" @click="doImport">导入 CSV</el-button>
      </div>
      <div class="ep-row">
        <el-input v-model="manualText" type="textarea" :rows="3"
                  placeholder="或手动录入，每行：章号,阅读量,留存率,评论数（如 1,12000,85%,45）" />
        <el-button size="small" :loading="importing" :disabled="!manualText.trim()" @click="doManual">手动录入</el-button>
      </div>

      <div v-if="!stats.has_data" class="ep-empty">{{ stats.guidance || '暂无复盘数据' }}</div>
      <template v-else>
        <p class="ep-muted">{{ stats.guidance }}</p>
        <svg v-if="stats.curve_ready && curvePoints" class="ep-curve" viewBox="0 0 100 40" preserveAspectRatio="none">
          <line v-for="i in 4" :key="i" x1="0" :y1="i * 10" x2="100" :y2="i * 10" stroke="#eee" stroke-width="0.3" />
          <polyline :points="curvePoints" fill="none" stroke="#5b4bd6" stroke-width="0.8" />
          <circle v-for="(p, i) in curveDots" :key="i" :cx="p.x" :cy="p.y" r="0.9" fill="#5b4bd6" />
        </svg>
        <el-table :data="stats.rows" size="small" max-height="240">
          <el-table-column label="章" width="70">
            <template #default="{ row }">第{{ row.ch }}章</template>
          </el-table-column>
          <el-table-column prop="title" label="标题" min-width="120" show-overflow-tooltip />
          <el-table-column prop="reads" label="阅读量" width="100" />
          <el-table-column label="留存率" width="90">
            <template #default="{ row }">{{ row.retention == null ? '—' : (row.retention * 100).toFixed(1) + '%' }}</template>
          </el-table-column>
          <el-table-column prop="comments" label="评论数" width="90" />
        </el-table>
        <div v-if="(stats.churn || []).length" class="ep-churn">
          <h4>流失最多</h4>
          <el-tag v-for="(c, i) in stats.churn" :key="i" type="warning" effect="plain" class="ep-churn-tag">
            第{{ c.from_ch }}→{{ c.to_ch }}章 流失 {{ (c.drop * 100).toFixed(1) }}%
          </el-tag>
        </div>
      </template>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  checkExport, exportBundle, getReadingStats, importReadingStats,
  listExportPresets,
} from '../../api/export'

const props = defineProps({
  pid: { type: String, required: true },
  presetEnabled: { type: Boolean, default: false },
  reviewEnabled: { type: Boolean, default: false },
  sourcesEnabled: { type: Boolean, default: false },
})
const includeSources = ref(false)

const TYPE_LABEL = {
  compliance: '敏感词', empty: '空章', wordcount: '字数异常',
  duplicate_title: '标题重复', missing: '缺失章节',
}
const typeLabel = (t) => TYPE_LABEL[t] || t

const presets = ref([])
const presetId = ref('')
const checking = ref(false)
const exporting = ref(false)
const checkResult = ref(null)
const ignored = ref([])

const csvFile = ref(null)
const manualText = ref('')
const importing = ref(false)
const stats = reactive({ has_data: false, rows: [], churn: [], curve_ready: false, guidance: '' })

onMounted(async () => {
  if (!props.presetEnabled) return
  await loadPresets()
  await loadStats()
})

async function loadPresets() {
  try {
    const res = await listExportPresets(props.pid)
    presets.value = res.presets || []
    presetId.value = res.default || (presets.value[0]?.id || '')
  } catch (e) {
    ElMessage.error(errText(e, '加载预设失败'))
  }
}

async function doCheck() {
  checking.value = true
  try {
    checkResult.value = await checkExport(props.pid, { ignored: ignored.value })
    if (!checkResult.value.issues.length) ElMessage.success('检查通过')
  } catch (e) {
    ElMessage.error(errText(e, '检查失败'))
  } finally {
    checking.value = false
  }
}

async function ignoreIssue(row) {
  try {
    const { value } = await ElMessageBox.prompt(
      `忽略「第${row.chapter_no}章 ${typeLabel(row.type)}」，请填写原因：`,
      '忽略并记录原因',
      { inputPlaceholder: '例如：平台允许该表述 / 已人工确认', inputPattern: /\S+/, inputErrorMessage: '原因不能为空' },
    )
    ignored.value.push({ chapter_no: row.chapter_no, type: row.type, reason: value })
    await doCheck()
  } catch (e) { /* 取消 */ }
}

async function doExport() {
  // 生成前自动检查一次：有未忽略的问题时二次确认
  exporting.value = true
  try {
    if (!checkResult.value) await doCheck()
    const remaining = checkResult.value?.issues?.length || 0
    if (remaining) {
      await ElMessageBox.confirm(`仍有 ${remaining} 项未忽略的问题，确定继续生成发布包？`, '继续导出', { type: 'warning' })
    }
    const blob = await exportBundle(props.pid, {
      preset_id: presetId.value, ignored: ignored.value,
      include_sources: props.sourcesEnabled && includeSources.value,
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'publish-bundle.zip'
    a.click()
    URL.revokeObjectURL(url)
    ElMessage.success('发布包已生成')
  } catch (e) {
    if (e !== 'cancel') ElMessage.error(errText(e, '生成发布包失败'))
  } finally {
    exporting.value = false
  }
}

function onFileChange(file) {
  csvFile.value = file.raw
}

async function doImport() {
  if (!csvFile.value) return
  importing.value = true
  try {
    const fd = new FormData()
    fd.append('file', csvFile.value)
    const res = await importReadingStats(props.pid, fd)
    ElMessage.success(`导入 ${res.imported} 行${res.skipped_count ? `，跳过 ${res.skipped_count} 行` : ''}`)
    await loadStats()
  } catch (e) {
    ElMessage.error(errText(e, '导入失败'))
  } finally {
    importing.value = false
  }
}

async function doManual() {
  const rows = manualText.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean).map((line) => {
    const [ch, reads, retention, comments] = line.split(/[,，]/)
    return { ch, reads, retention, comments }
  })
  if (!rows.length) return
  importing.value = true
  try {
    const fd = new FormData()
    fd.append('rows', JSON.stringify(rows))
    const res = await importReadingStats(props.pid, fd)
    ElMessage.success(`录入 ${res.imported} 行`)
    await loadStats()
  } catch (e) {
    ElMessage.error(errText(e, '录入失败'))
  } finally {
    importing.value = false
  }
}

async function loadStats() {
  if (!props.reviewEnabled) return
  try {
    Object.assign(stats, await getReadingStats(props.pid))
  } catch (e) { /* 开关关闭或暂无数据 */ }
}

const curveRows = computed(() => (stats.rows || []).filter((r) => r.retention != null))
const curveDots = computed(() => {
  const rows = curveRows.value
  if (rows.length < 2) return []
  const n = rows.length
  return rows.map((r, i) => ({ x: n === 1 ? 0 : (i / (n - 1)) * 100, y: 38 - r.retention * 34 }))
})
const curvePoints = computed(() => curveDots.value.map((p) => `${p.x},${p.y}`).join(' '))

function errText(e, fallback) {
  return e?.response?.data?.detail || e?.message || fallback
}
</script>

<style scoped>
.ep { display: flex; flex-direction: column; gap: 16px; }
.ep-head .ep-title { font-size: 18px; font-weight: 600; }
.ep-hint, .ep-muted { color: var(--muted); font-size: 12px; }
.ep-card { background: #fff; border: 1px solid var(--line, #eee); border-radius: 10px; padding: 16px; }
.ep-card h3 { margin: 0 0 12px; font-size: 15px; }
.ep-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.ep-upload { width: 320px; }
.ep-upload-tip { font-size: 12px; color: var(--muted); }
.ep-actions { display: flex; gap: 10px; margin-bottom: 10px; }
.ep-summary { font-size: 13px; margin-bottom: 8px; }
.ep-summary .danger { color: #d9534f; }
.ep-ok { color: #2e9e5b; font-size: 13px; }
.ep-empty { padding: 24px; text-align: center; color: var(--muted); background: #fafafa; border-radius: 8px; }
.ep-curve { width: 100%; height: 120px; border: 1px solid #f0f0f0; border-radius: 6px; margin-bottom: 10px; }
.ep-churn { margin-top: 10px; }
.ep-churn h4 { margin: 0 0 8px; font-size: 13px; }
.ep-churn-tag { margin-right: 8px; }
</style>
