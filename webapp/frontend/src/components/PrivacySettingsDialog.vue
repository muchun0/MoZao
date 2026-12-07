<template>
  <span class="privacy-entry">
    <el-button size="small" @click="open">隐私与来源</el-button>

    <el-dialog v-model="visible" title="隐私与数据用途" width="640px" append-to-body>
      <el-alert v-if="redactionEnabled && form.redact_level === 'off'" type="warning" :closable="false" show-icon
                title="当前关闭脱敏：提示词会以原文发送到模型接口。"
                description="建议至少选择「仅联系方式与证件」，真实姓名可登记到下方词表后选择「全部」。" />
      <el-form v-if="redactionEnabled" label-width="120px" style="margin-top: 12px">
        <el-form-item label="脱敏档位">
          <el-radio-group v-model="form.redact_level">
            <el-radio value="off">关闭</el-radio>
            <el-radio value="contact">仅联系方式与证件</el-radio>
            <el-radio value="full">全部（含真实人名与机构）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="人名白名单">
          <el-input v-model="form.name_whitelist" type="textarea" :rows="2"
                    placeholder="主角/虚构角色名，每行一个；这些名字不参与脱敏" />
        </el-form-item>
        <el-form-item label="真实人名/机构">
          <el-input v-model="form.custom_terms" type="textarea" :rows="2"
                    placeholder="需要脱敏的真实姓名或机构名，每行一个（仅「全部」档生效）" />
        </el-form-item>
      </el-form>

      <template v-if="redactionEnabled">
        <el-divider content-position="left">本地脱敏预览（不保存、不记日志）</el-divider>
        <el-input v-model="previewText" type="textarea" :rows="3"
                  placeholder="粘贴一段文本，查看会发送给模型的内容" />
        <div class="privacy-preview-actions">
          <el-button size="small" :loading="previewing" @click="runPreview">预览</el-button>
        </div>
        <div v-if="previewResult" class="privacy-preview-result">
          <p><b>实际发送：</b></p>
          <pre>{{ previewResult.redacted }}</pre>
          <p><b>本地回填：</b></p>
          <pre>{{ previewResult.restored }}</pre>
          <p v-if="(previewResult.hits || []).length" class="privacy-hits">
            命中 {{ previewResult.hits.length }} 项：
            <el-tag v-for="h in previewResult.hits" :key="h.placeholder" size="small" effect="plain">
              {{ h.placeholder }} ← {{ h.category }}
            </el-tag>
          </p>
        </div>
      </template>

      <div v-if="sourcesEnabled" class="privacy-sources">
        <el-divider content-position="left">素材来源</el-divider>
        <p v-if="sources.total">
          已登记 {{ sources.total }} 条素材，<b :class="{ 'privacy-missing': sources.missing }">
          未填来源 {{ sources.missing }} 条</b>。未填来源只标红提示，不阻塞生成。
        </p>
        <p v-else class="privacy-muted">暂无素材。来源在「设定档案 → 导入素材」时登记。</p>
      </div>

      <el-button link type="primary" @click="openTerms">查看《数据用途与隐私声明》</el-button>

      <template #footer>
        <el-button @click="visible = false">取消</el-button>
        <el-button v-if="redactionEnabled" type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="termsVisible" title="数据用途与隐私声明" width="680px" append-to-body>
      <div class="privacy-terms-version" v-if="terms.version">版本：{{ terms.version }}</div>
      <pre class="privacy-terms">{{ terms.content }}</pre>
    </el-dialog>
  </span>
</template>

<script setup>
import { reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  getPrivacy, getPrivacyTerms, getProjectSources, redactPreview, savePrivacy,
} from '../api/privacy'

const props = defineProps({
  pid: { type: String, required: true },
  redactionEnabled: { type: Boolean, default: false },
  sourcesEnabled: { type: Boolean, default: false },
})

const visible = ref(false)
const saving = ref(false)
const previewing = ref(false)
const previewText = ref('')
const previewResult = ref(null)
const sources = reactive({ total: 0, missing: 0 })
const form = reactive({ redact_level: 'contact', name_whitelist: '', custom_terms: '' })
const termsVisible = ref(false)
const terms = reactive({ version: '', content: '' })

function lines(value) {
  return String(value || '').split(/\r?\n/).map((s) => s.trim()).filter(Boolean)
}

async function open() {
  previewResult.value = null
  if (!props.redactionEnabled && props.sourcesEnabled) {
    visible.value = true
    await loadSources()
    return
  }
  try {
    const r = await getPrivacy(props.pid)
    form.redact_level = r.redact_level || 'contact'
    form.name_whitelist = (r.name_whitelist || []).join('\n')
    form.custom_terms = (r.custom_terms || []).join('\n')
    visible.value = true
    if (props.sourcesEnabled) await loadSources()
  } catch (e) {
    // 隐私接口关闭但来源开启时，仍可查看来源登记情况
    if (props.sourcesEnabled) {
      visible.value = true
      await loadSources()
      return
    }
    ElMessage.warning(e?.response?.data?.detail || '隐私配置暂不可用')
  }
}

async function loadSources() {
  try {
    const r = await getProjectSources(props.pid)
    sources.total = r.total || 0
    sources.missing = r.missing || 0
  } catch (e) {
    sources.total = 0
    sources.missing = 0
  }
}

async function save() {
  saving.value = true
  try {
    await savePrivacy(props.pid, {
      redact_level: form.redact_level,
      name_whitelist: lines(form.name_whitelist),
      custom_terms: lines(form.custom_terms),
    })
    ElMessage.success('已保存，下一次生成生效')
    visible.value = false
  } catch (e) {
    ElMessage.error(e?.response?.data?.detail || '保存失败')
  } finally {
    saving.value = false
  }
}

async function runPreview() {
  if (!previewText.value.trim()) { ElMessage.warning('先粘贴一段文本'); return }
  previewing.value = true
  try {
    previewResult.value = await redactPreview({
      project_id: props.pid,
      text: previewText.value,
      redact_level: form.redact_level,
      name_whitelist: lines(form.name_whitelist),
      custom_terms: lines(form.custom_terms),
    })
  } catch (e) {
    ElMessage.error(e?.response?.data?.detail || '预览失败')
  } finally {
    previewing.value = false
  }
}

async function openTerms() {
  try {
    const r = await getPrivacyTerms(props.pid)
    terms.version = r.version || ''
    terms.content = r.content || ''
    termsVisible.value = true
  } catch (e) {
    ElMessage.warning(e?.response?.data?.detail || '声明暂不可用')
  }
}
</script>

<style scoped>
.privacy-preview-actions { margin-top: 8px; }
.privacy-preview-result pre,
.privacy-terms {
  white-space: pre-wrap;
  word-break: break-word;
  background: var(--indigo-soft, #f3f4f8);
  padding: 10px;
  border-radius: 6px;
  font-size: 13px;
  max-height: 220px;
  overflow: auto;
}
.privacy-hits { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.privacy-missing { color: var(--el-color-danger, #d9534f); }
.privacy-muted { color: var(--muted, #888); }
.privacy-terms-version { color: var(--muted, #888); margin-bottom: 8px; }
</style>
