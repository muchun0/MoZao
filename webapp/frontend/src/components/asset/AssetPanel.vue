<template>
  <div v-loading="loading" class="asset-panel">
    <header class="ap-head">
      <div>
        <div class="ap-title">创作资产包</div>
        <p class="ap-hint">资产是快照：应用到本书后与资产解耦，改资产不影响已应用的书，只提示引用书目。</p>
      </div>
      <div class="ap-actions">
        <el-button size="small" @click="openDistill">从本书沉淀</el-button>
        <el-button size="small" @click="pickFile">导入 .mzpack</el-button>
        <input ref="fileInput" type="file" accept=".mzpack" class="ap-file" @change="doImport" />
      </div>
    </header>

    <el-radio-group v-model="typeFilter" size="small" class="ap-filter" @change="loadList">
      <el-radio-button value="">全部</el-radio-button>
      <el-radio-button v-for="t in types" :key="t" :value="t">{{ typeLabel(t) }}</el-radio-button>
    </el-radio-group>

    <el-table :data="assets" size="small" empty-text="暂无资产，可从本书沉淀或导入资产包" height="100%">
      <el-table-column prop="name" label="名称" min-width="180" show-overflow-tooltip />
      <el-table-column label="类型" width="110">
        <template #default="{ row }">
          <el-tag size="small" effect="plain">{{ typeLabel(row.asset_type) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="来源" min-width="150" show-overflow-tooltip>
        <template #default="{ row }">
          {{ row.source_project_id ? `书 ${row.source_project_id} · ${row.source_range || '—'}` : '本机导入' }}
        </template>
      </el-table-column>
      <el-table-column prop="item_count" label="条目" width="70" />
      <el-table-column label="操作" width="270" fixed="right">
        <template #default="{ row }">
          <el-button link size="small" type="primary" @click="doApply(row)">应用</el-button>
          <el-button link size="small" @click="openDetail(row)">详情</el-button>
          <el-button link size="small" @click="doExport(row)">导出</el-button>
          <el-button link size="small" @click="doRename(row)">改名</el-button>
          <el-button link size="small" type="danger" @click="doDelete(row)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- 沉淀 -->
    <el-dialog v-model="distillVisible" title="从本书沉淀资产" width="460px">
      <el-form label-width="78px">
        <el-form-item label="名称">
          <el-input v-model="distillForm.name" maxlength="128" placeholder="如：我的悬疑风格" />
        </el-form-item>
        <el-form-item label="类型">
          <el-checkbox-group v-model="distillForm.types">
            <el-checkbox v-for="t in types" :key="t" :value="t">{{ typeLabel(t) }}</el-checkbox>
          </el-checkbox-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="distillVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="doDistill">沉淀</el-button>
      </template>
    </el-dialog>

    <!-- 详情 -->
    <el-drawer v-model="detailVisible" :title="detail?.name || '资产详情'" size="46%">
      <div v-if="detail" class="ap-detail">
        <p class="ap-meta">
          {{ typeLabel(detail.asset_type) }}｜来源：{{ detail.source_project_id || '导入' }}
          ｜条目 {{ detail.item_count }}
        </p>
        <div class="ap-refs">
          <div class="ap-subtitle">引用书目</div>
          <div v-if="detail.references?.length">
            <el-tag v-for="r in detail.references" :key="r.project_id" size="small" class="ap-ref-tag">
              {{ r.title || r.project_id }}
            </el-tag>
          </div>
          <span v-else class="ap-muted">暂无书引用该资产</span>
        </div>
        <div class="ap-subtitle">资产快照</div>
        <pre class="ap-json">{{ JSON.stringify(detail.asset?.items || [], null, 2) }}</pre>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  listAssets, getAsset, distillAssets, updateAsset, deleteAsset, applyAsset,
  exportAsset, importAsset,
} from '../../api/assets'

const props = defineProps({ pid: { type: String, required: true } })

const labels = { style: '风格', world: '设定', foreshadow: '伏笔', terms: '术语' }
const types = ['style', 'world', 'foreshadow', 'terms']
const typeLabel = (t) => labels[t] || t

const loading = ref(false)
const submitting = ref(false)
const assets = ref([])
const typeFilter = ref('')
const fileInput = ref(null)

const distillVisible = ref(false)
const distillForm = reactive({ name: '', types: [...types] })

const detailVisible = ref(false)
const detail = ref(null)

const errorDetail = (e) => {
  const d = e?.response?.data?.detail
  return typeof d === 'string' ? d : d?.message || ''
}

async function loadList() {
  loading.value = true
  try {
    const data = await listAssets(typeFilter.value || undefined)
    assets.value = data.items || []
  } catch (e) {
    if (e?.response?.status !== 404) ElMessage.error('资产列表加载失败')
  } finally {
    loading.value = false
  }
}

function openDistill() {
  distillForm.name = ''
  distillForm.types = [...types]
  distillVisible.value = true
}

async function doDistill() {
  if (!distillForm.name.trim()) { ElMessage.warning('请填写资产名称'); return }
  if (!distillForm.types.length) { ElMessage.warning('请至少选择一类资产'); return }
  submitting.value = true
  try {
    const data = await distillAssets({
      project_id: props.pid, name: distillForm.name.trim(), types: distillForm.types,
    })
    ElMessage.success(`已沉淀 ${data.total} 个资产`)
    distillVisible.value = false
    await loadList()
  } catch (e) {
    ElMessage.error(errorDetail(e) || '沉淀失败')
  } finally {
    submitting.value = false
  }
}

function pickFile() { fileInput.value?.click() }

async function doImport(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file) return
  const form = new FormData()
  form.append('file', file)
  try {
    const data = await importAsset(form)
    ElMessage.success(`已导入「${data.name}」，条目 ${data.item_count}`)
    await loadList()
  } catch (e) {
    ElMessage.error(errorDetail(e) || '导入失败（资产包非法或已存在同名资产）')
  }
}

async function openDetail(row) {
  try {
    detail.value = await getAsset(row.id)
    detailVisible.value = true
  } catch (e) {
    ElMessage.error(errorDetail(e) || '资产详情加载失败')
  }
}

async function doApply(row, overwrite = false) {
  try {
    const data = await applyAsset(row.id, { project_id: props.pid, overwrite })
    const conflicts = data.conflicts || []
    if (conflicts.length && !overwrite) {
      const names = conflicts.map(x => x.name).slice(0, 5).join('、')
      await ElMessageBox.confirm(
        `以下条目已存在，已保留原书内容：${names}。是否覆盖风格类设置？`, '应用冲突',
        { type: 'warning', confirmButtonText: '覆盖风格', cancelButtonText: '保留原书' },
      ).catch(() => null)
      if (conflicts.some(x => x.kind === 'style')) await doApply(row, true)
    } else {
      ElMessage.success(`已应用（新增 ${data.created} 条，冲突 ${conflicts.length} 条）`)
    }
  } catch (e) {
    ElMessage.error(errorDetail(e) || '应用失败')
  }
}

async function doExport(row) {
  try {
    const blob = await exportAsset(row.id)
    const url = URL.createObjectURL(new Blob([blob], { type: 'application/zip' }))
    const a = document.createElement('a')
    a.href = url
    a.download = `${row.asset_type}-${row.id}.mzpack`
    a.click()
    URL.revokeObjectURL(url)
  } catch (e) {
    ElMessage.error(errorDetail(e) || '导出失败')
  }
}

async function doRename(row) {
  try {
    const { value } = await ElMessageBox.prompt('新的资产名称', '改名', {
      inputValue: row.name, inputPattern: /\S+/, inputErrorMessage: '名称不能为空',
    })
    await updateAsset(row.id, { name: value.trim() })
    ElMessage.success('已改名')
    await loadList()
  } catch (e) {
    if (e !== 'cancel') ElMessage.error(errorDetail(e) || '改名失败')
  }
}

async function doDelete(row, force = false) {
  if (!force) {
    try {
      await ElMessageBox.confirm(`确定删除「${row.name}」？已应用到书中的内容不受影响。`, '删除确认',
        { type: 'warning' })
    } catch { return }
  }
  try {
    await deleteAsset(row.id, force)
    ElMessage.success('已删除')
    await loadList()
  } catch (e) {
    const refs = e?.response?.data?.detail?.references
    if (e?.response?.status === 409 && refs?.length) {
      const names = refs.map(r => r.title || r.project_id).join('、')
      try {
        await ElMessageBox.confirm(`该资产正被这些书引用：${names}。仍要删除吗？`, '仍有引用',
          { type: 'warning' })
      } catch { return }
      await doDelete(row, true)
    } else {
      ElMessage.error(errorDetail(e) || '删除失败')
    }
  }
}

onMounted(loadList)
</script>

<style scoped>
.asset-panel { display: flex; flex-direction: column; gap: 12px; height: 100%; }
.ap-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.ap-title { font-family: var(--serif); font-size: 18px; color: var(--ink); }
.ap-hint { margin: 4px 0 0; font-size: 12px; color: var(--muted); }
.ap-actions { display: flex; gap: 8px; flex-shrink: 0; }
.ap-file { display: none; }
.ap-filter { align-self: flex-start; }
.ap-detail { display: flex; flex-direction: column; gap: 14px; }
.ap-meta { font-size: 13px; color: var(--muted); margin: 0; }
.ap-subtitle { font-weight: 600; margin-bottom: 6px; color: var(--ink); }
.ap-ref-tag { margin: 0 6px 6px 0; }
.ap-json {
  margin: 0; padding: 12px; border-radius: 8px; background: #f7f5ef;
  font-size: 12px; line-height: 1.55; max-height: 60vh; overflow: auto;
}
.ap-muted { color: var(--muted); font-size: 12px; }
</style>
