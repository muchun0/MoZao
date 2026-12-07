<template>
  <div v-loading="loading" class="ap">
    <header class="ap-head">
      <div class="ap-title">设定档案</div>
      <div class="ap-actions">
        <el-input v-model="query" size="small" clearable placeholder="按名称 / 别名检索（错一字也能命中）"
                  style="width: 260px" @keyup.enter="loadList" @clear="loadList" />
        <el-button size="small" @click="loadList">检索</el-button>
        <el-button size="small" @click="openCreate">新增条目</el-button>
        <el-button size="small" @click="openImport">导入素材</el-button>
        <el-dropdown trigger="click" @command="doExport">
          <el-button size="small">导出 ▾</el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="md">Markdown（人读）</el-dropdown-item>
              <el-dropdown-item command="json">JSON（可再导入）</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-button size="small" text @click="doRebuild">重建索引</el-button>
      </div>
    </header>
    <p class="ap-hint">档案是记忆账本的只读投影；编辑保存后「下一章生成」生效，不改写已生成章节。</p>

    <div class="ap-body">
      <aside class="ap-groups">
        <button type="button" :class="{ active: activeGroup === ALL }" @click="activeGroup = ALL">
          <span>全部</span><span class="ap-count">{{ allItems.length }}</span>
        </button>
        <button v-for="g in groups" :key="g.group" type="button"
                :class="{ active: activeGroup === g.group }" @click="activeGroup = g.group">
          <span>{{ g.group }}</span><span class="ap-count">{{ g.items.length }}</span>
        </button>
      </aside>

      <main class="ap-list">
        <el-table :data="visibleItems" size="small" empty-text="暂无条目" height="100%">
          <el-table-column prop="name" label="名称" min-width="180" show-overflow-tooltip />
          <el-table-column label="别名" min-width="140" show-overflow-tooltip>
            <template #default="{ row }">{{ (row.aliases || []).join('、') || '—' }}</template>
          </el-table-column>
          <el-table-column label="首 / 最近章" width="120">
            <template #default="{ row }">{{ fmtCh(row) }}</template>
          </el-table-column>
          <el-table-column label="来源" min-width="120" show-overflow-tooltip>
            <template #default="{ row }">{{ srcLabel(row.source) }}</template>
          </el-table-column>
          <el-table-column label="风险" width="82">
            <template #default="{ row }">
              <el-tag v-if="row.risk && row.risk.length" type="danger" size="small" effect="plain"
                      class="ap-risk" @click="showRisk(row)">风险 {{ row.risk.length }}</el-tag>
              <span v-else class="ap-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="150" fixed="right">
            <template #default="{ row }">
              <el-button link size="small" @click="openDetail(row)">查看</el-button>
              <el-button v-if="editable(row.kind)" link size="small" @click="openEdit(row)">编辑</el-button>
              <el-button v-if="editable(row.kind)" link size="small" type="danger" @click="doDelete(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </main>
    </div>

    <!-- 条目详情 -->
    <el-drawer v-model="detailVisible" title="条目详情" size="480px">
      <div v-if="detail" class="ap-detail">
        <h3>{{ detail.name }}</h3>
        <p class="ap-muted">{{ detail.group }} · {{ detail.kind }}</p>
        <p v-if="(detail.aliases || []).length"><b>别名：</b>{{ detail.aliases.join('、') }}</p>
        <p><b>提及章节：</b>
          <span v-if="(detail.mentions?.chapters || []).length">
            {{ detail.mentions.chapters.map((c) => c.no).join('、') }}
          </span>
          <span v-else class="ap-muted">暂无正文提及</span>
        </p>
        <p><b>来源：</b>{{ srcLabel(detail.source) }}</p>
        <div v-if="(detail.risk || []).length" class="ap-detail-risk">
          <h4>风险提示</h4>
          <el-alert v-for="(r, i) in detail.risk" :key="i" :title="riskLabel(r.type)"
                    :description="r.suggestion + (r.snippet ? `｜${r.snippet}` : '')"
                    type="warning" :closable="false" show-icon />
        </div>
      </div>
    </el-drawer>

    <!-- 新增 / 编辑 -->
    <el-drawer v-model="editVisible" :title="editMode === 'create' ? '新增条目' : '编辑条目'" size="480px">
      <el-form label-width="84px">
        <el-form-item v-if="editMode === 'create'" label="类型">
          <el-select v-model="form.kind" @change="onKindChange">
            <el-option v-for="k in editableKinds" :key="k.kind" :label="k.label" :value="k.kind" />
          </el-select>
        </el-form-item>
        <el-form-item label="名称"><el-input v-model="form.name" maxlength="80" /></el-form-item>
        <el-form-item v-if="form.kind === 'term'" label="别名">
          <el-input v-model="form.aliasText" placeholder="多个别名用、或逗号分隔" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="form.desc" type="textarea" :rows="6" maxlength="2000" show-word-limit />
        </el-form-item>
      </el-form>
      <p class="ap-hint">保存后影响下一章生成，不会改写已生成章节。</p>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitEdit">保存</el-button>
      </template>
    </el-drawer>

    <!-- 素材导入 -->
    <el-drawer v-model="importVisible" title="素材导入" size="560px">
      <el-form label-width="84px">
        <el-form-item label="文件">
          <el-upload :auto-upload="false" :limit="10" accept=".txt,.md,.docx"
                     :on-change="onFileChange" :on-remove="onFileRemove" drag class="ap-upload">
            <div class="ap-upload-tip">拖拽或点击上传 .txt / .md / .docx（单文件 ≤2MB，单次 ≤10 个）</div>
          </el-upload>
        </el-form-item>
        <el-form-item label="粘贴文本">
          <el-input v-model="importForm.text" type="textarea" :rows="4"
                    placeholder="也可直接粘贴素材文本" />
        </el-form-item>
        <el-form-item v-if="sourceRegistry" label="来源类型（必填）">
          <el-select v-model="importForm.source_type">
            <el-option label="原创" value="original" />
            <el-option label="公开资料" value="public" />
            <el-option label="授权" value="licensed" />
            <el-option label="拆书参考" value="teardown" />
          </el-select>
        </el-form-item>
        <el-form-item v-else label="来源类型">
          <el-select v-model="importForm.source_type">
            <el-option label="文件" value="file" />
            <el-option label="链接" value="url" />
            <el-option label="书名" value="book" />
            <el-option label="手工" value="manual" />
          </el-select>
        </el-form-item>
        <el-form-item label="来源引用">
          <el-input v-model="importForm.source_ref" placeholder="URL / 书名 / 文件名" />
        </el-form-item>
        <template v-if="sourceRegistry">
          <el-form-item label="来源链接">
            <el-input v-model="importForm.source_url" placeholder="https://…（公开资料建议填写）" />
          </el-form-item>
          <el-form-item label="授权说明">
            <el-input v-model="importForm.license_note" placeholder="授权范围 / 许可协议（可选）" />
          </el-form-item>
        </template>
        <el-form-item label="备注"><el-input v-model="importForm.source_note" /></el-form-item>
      </el-form>
      <div class="ap-import-actions">
        <el-button type="primary" size="small" :loading="importing" @click="submitImport">导入</el-button>
      </div>

      <div class="ap-materials">
        <div class="ap-materials-head">
          <h4>已导入素材</h4>
          <el-checkbox v-if="sourceRegistry" v-model="onlyMissingSource" size="small">
            仅看未填来源（{{ missingSourceCount }}）
          </el-checkbox>
        </div>
        <el-empty v-if="!filteredMaterials.length" description="暂无素材" :image-size="60" />
        <div v-for="m in filteredMaterials" :key="m.mid" class="ap-material">
          <div class="ap-material-main">
            <b>{{ m.title }}</b>
            <span class="ap-muted">{{ srcLabel(m) }}</span>
            <el-tag v-if="m.risk && m.risk.length" type="danger" size="small" effect="plain">
              风险 {{ m.risk.length }}
            </el-tag>
            <el-tag v-if="sourceRegistry && m.source_missing" type="danger" size="small" effect="dark">
              未填来源
            </el-tag>
            <a v-if="m.source_url" :href="m.source_url" target="_blank" rel="noopener"
               class="ap-source-link">出处</a>
          </div>
          <div class="ap-material-actions">
            <el-button size="small" @click="adopt(m)" :disabled="!((m.candidates || []).length)">
              采纳 {{ (m.candidates || []).length }} 条
            </el-button>
          </div>
        </div>
      </div>
    </el-drawer>

    <!-- 风险详情 -->
    <el-dialog v-model="riskVisible" title="风险提示" width="520px">
      <el-alert v-for="(r, i) in riskItems" :key="i" :title="riskLabel(r.type)"
                :description="r.suggestion + (r.snippet ? `｜${r.snippet}` : '')"
                type="warning" :closable="false" show-icon class="ap-risk-alert" />
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  adoptMaterial, createArchiveEntity, deleteArchiveEntity, exportArchive,
  importMaterial, listArchive, listMaterials, rebuildArchive,
  updateArchiveEntity,
} from '../../api/archive'

const props = defineProps({ pid: { type: String, required: true } })

const ALL = '全部'
const DESC_FIELD = {
  character: 'desc', location: 'terrain', faction: 'goal', item: 'effect',
  enemy: 'behavior', term: 'definition', foreshadow: 'content',
}
const KIND_LABEL = {
  character: '人物', enemy: '生物', location: '地点', faction: '势力',
  item: '物品', term: '术语', foreshadow: '伏笔',
}

const loading = ref(false)
const saving = ref(false)
const importing = ref(false)
const query = ref('')
const activeGroup = ref(ALL)
const groups = ref([])
const version = ref('')
const materials = ref([])
const sourceRegistry = ref(false)
const onlyMissingSource = ref(false)

const missingSourceCount = computed(
  () => materials.value.filter((m) => m.source_missing).length)
const filteredMaterials = computed(
  () => (onlyMissingSource.value ? materials.value.filter((m) => m.source_missing) : materials.value))

const allItems = computed(() => groups.value.flatMap((g) => g.items || []))
const visibleItems = computed(() => {
  if (activeGroup.value === ALL) return allItems.value
  const g = groups.value.find((x) => x.group === activeGroup.value)
  return g ? g.items : []
})
const editableKinds = Object.keys(KIND_LABEL).map((kind) => ({ kind, label: KIND_LABEL[kind] }))

const detailVisible = ref(false)
const detail = ref(null)
const riskVisible = ref(false)
const riskItems = ref([])

const editVisible = ref(false)
const editMode = ref('create')
const form = reactive({ kind: 'character', name: '', desc: '', aliasText: '', eid: '', base: {} })

const importVisible = ref(false)
const uploadFiles = ref([])
const importForm = reactive({
  text: '', source_type: 'file', source_ref: '', source_note: '',
  source_url: '', license_note: '',
})

function editable(kind) {
  return Object.prototype.hasOwnProperty.call(DESC_FIELD, kind)
}

function fmtCh(row) {
  const a = row.first_ch == null ? '—' : row.first_ch
  const b = row.last_ch == null ? '—' : row.last_ch
  return `${a} / ${b}`
}

function srcLabel(input) {
  // 素材行（含 mid）优先展示 R43 来源类型；档案行仍传 source 对象
  if (input && typeof input === 'object' && Object.prototype.hasOwnProperty.call(input, 'mid')) {
    if (input.source_type) {
      const label = { original: '原创', public: '公开资料', licensed: '授权', teardown: '拆书参考' }[input.source_type]
      return `来源：${label || input.source_type}${input.source_note ? `（${input.source_note}）` : ''}`
    }
    if (sourceRegistry.value) return '未填来源'
  }
  const source = input
  if (!source) return '未标来源'
  if (source.ref && source.type === 'url') return source.ref
  if (source.ref) return `${source.type || '文件'}：${source.ref}`
  return source.type ? `${source.type}（未标来源）` : '未标来源'
}

function riskLabel(type) {
  return type === 'sensitive' ? '敏感内容' : (type === 'long_quote' ? '疑似长段引用' : '风险')
}

async function loadList() {
  loading.value = true
  try {
    const data = await listArchive(props.pid, { q: query.value.trim() })
    groups.value = data.groups || []
    version.value = data.version || ''
    if (activeGroup.value !== ALL && !groups.value.some((g) => g.group === activeGroup.value)) {
      activeGroup.value = ALL
    }
  } catch (e) {
    if (e?.response?.status !== 404) ElMessage.error('档案加载失败')
    groups.value = []
  } finally {
    loading.value = false
  }
}

async function loadMaterialList() {
  try {
    const data = await listMaterials(props.pid)
    materials.value = data.items || []
    sourceRegistry.value = !!data.source_registry
  } catch (e) {
    materials.value = []
    sourceRegistry.value = false
  }
}

function openDetail(row) {
  detail.value = row
  detailVisible.value = true
}

function showRisk(row) {
  riskItems.value = row.risk || []
  riskVisible.value = true
}

function openCreate() {
  editMode.value = 'create'
  Object.assign(form, { kind: 'character', name: '', desc: '', aliasText: '', eid: '', base: {} })
  editVisible.value = true
}

function openEdit(row) {
  editMode.value = 'edit'
  const base = row.fields || {}
  Object.assign(form, {
    kind: row.kind, name: row.name, eid: row.id, base,
    desc: base[DESC_FIELD[row.kind]] || '',
    aliasText: (row.aliases || []).join('、'),
  })
  editVisible.value = true
}

function onKindChange() {
  form.desc = ''
}

function buildFields() {
  const fields = { name: form.name.trim() }
  const descField = DESC_FIELD[form.kind]
  if (descField) fields[descField] = form.desc
  if (form.kind === 'term') {
    fields.aliases = form.aliasText.split(/[、,，]/).map((s) => s.trim()).filter(Boolean)
    fields.definition = form.desc
  }
  return fields
}

async function submitEdit() {
  if (!form.name.trim()) { ElMessage.warning('名称不能为空'); return }
  saving.value = true
  try {
    const fields = buildFields()
    if (editMode.value === 'create') {
      await createArchiveEntity(props.pid, { kind: form.kind, fields, expected_version: version.value })
    } else {
      await updateArchiveEntity(props.pid, form.eid, { fields, expected_version: version.value })
    }
    ElMessage.success('已保存，下一章生成生效')
    editVisible.value = false
    await loadList()
  } catch (e) {
    if (e?.response?.status === 409) ElMessage.error('档案已被其他编辑更新，请刷新后重试')
    else ElMessage.error('保存失败')
  } finally {
    saving.value = false
  }
}

async function doDelete(row) {
  try {
    await ElMessageBox.confirm(`确定删除「${row.name}」？只删除档案条目，不改写已生成章节。`, '删除确认', { type: 'warning' })
  } catch { return }
  try {
    await deleteArchiveEntity(props.pid, row.id, version.value)
    ElMessage.success('已删除')
    await loadList()
  } catch (e) {
    if (e?.response?.status === 409) ElMessage.error('档案已被其他编辑更新，请刷新后重试')
    else ElMessage.error('删除失败')
  }
}

async function doRebuild() {
  try {
    await rebuildArchive(props.pid)
    ElMessage.success('索引已重建')
    await loadList()
  } catch (e) {
    ElMessage.error('重建失败')
  }
}

async function doExport(fmt) {
  try {
    const blob = await exportArchive(props.pid, fmt)
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `设定档案.${fmt === 'md' ? 'md' : 'json'}`
    a.click()
    URL.revokeObjectURL(url)
  } catch (e) {
    ElMessage.error('导出失败')
  }
}

async function openImport() {
  importVisible.value = true
  await loadMaterialList()
  // R43：来源登记开启时默认「原创」，避免用户漏填必填项
  if (sourceRegistry.value && !['original', 'public', 'licensed', 'teardown'].includes(importForm.source_type)) {
    importForm.source_type = 'original'
  }
}

function onFileChange(file, fileList) {
  uploadFiles.value = fileList.map((f) => f.raw).filter(Boolean)
}

function onFileRemove(file, fileList) {
  uploadFiles.value = fileList.map((f) => f.raw).filter(Boolean)
}

async function submitImport() {
  if (!uploadFiles.value.length && !importForm.text.trim()) {
    ElMessage.warning('请选择文件或粘贴文本'); return
  }
  importing.value = true
  try {
    const fd = new FormData()
    uploadFiles.value.forEach((f) => fd.append('files', f))
    fd.append('text', importForm.text)
    fd.append('source_type', importForm.source_type)
    fd.append('source_ref', importForm.source_ref)
    fd.append('source_note', importForm.source_note)
    fd.append('source_url', importForm.source_url || '')
    fd.append('license_note', importForm.license_note || '')
    const data = await importMaterial(props.pid, fd)
    ElMessage.success(`已导入 ${data.count} 份素材`)
    importForm.text = ''
    uploadFiles.value = []
    await loadMaterialList()
  } catch (e) {
    const detailMsg = e?.response?.data?.detail
    ElMessage.error(typeof detailMsg === 'string' ? detailMsg : '导入失败')
  } finally {
    importing.value = false
  }
}

async function adopt(m) {
  try {
    const data = await adoptMaterial(props.pid, m.mid, {})
    ElMessage.success(`已采纳 ${data.adopted.length} 条档案`)
    await loadList()
    await loadMaterialList()
  } catch (e) {
    ElMessage.error('采纳失败')
  }
}

loadList()
</script>

<style scoped>
.ap { display: flex; flex-direction: column; gap: 10px; height: 100%; min-height: 420px; }
.ap-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.ap-title { font-size: 16px; font-weight: 600; color: var(--ink); }
.ap-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ap-hint { margin: 0; font-size: 12px; color: var(--muted); }
.ap-body { display: flex; gap: 12px; flex: 1; min-height: 360px; }
.ap-groups { width: 150px; display: flex; flex-direction: column; gap: 4px; flex-shrink: 0; }
.ap-groups button {
  display: flex; align-items: center; justify-content: space-between; width: 100%;
  padding: 7px 10px; border: 0; border-radius: 8px; background: transparent;
  color: var(--ink-soft); font: inherit; font-size: 13px; text-align: left; cursor: pointer;
}
.ap-groups button:hover { background: var(--indigo-soft); }
.ap-groups button.active { background: var(--indigo); color: #e9e4d2; }
.ap-count { font-size: 11px; opacity: .7; font-variant-numeric: tabular-nums; }
.ap-list { flex: 1; min-width: 0; }
.ap-muted { color: var(--muted); font-size: 12px; }
.ap-risk { cursor: pointer; }
.ap-detail h3 { margin: 0 0 4px; }
.ap-detail-risk { margin-top: 16px; display: flex; flex-direction: column; gap: 8px; }
.ap-upload { width: 100%; }
.ap-upload-tip { font-size: 12px; color: var(--muted); line-height: 1.5; }
.ap-import-actions { margin: 4px 0 12px; }
.ap-materials h4 { margin: 8px 0; }
.ap-materials-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.ap-source-link { font-size: 12px; color: var(--indigo, #3a4a8a); }
.ap-material {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 8px 0; border-top: 1px solid var(--line, #eee);
}
.ap-material-main { display: flex; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
.ap-risk-alert { margin-bottom: 8px; }
</style>
