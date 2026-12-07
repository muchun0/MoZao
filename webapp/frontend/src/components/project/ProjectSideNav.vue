<template>
  <!-- 项目详情左侧栏导航：图标 + 名称，激活态深靛蓝实底 -->
  <aside class="pd-nav">
    <div v-for="g in groups" :key="g.label" class="nav-group">
      <div class="nav-group-title">{{ g.label }}</div>
      <div class="nav-list" role="tablist" :aria-label="g.label">
        <button
          v-for="item in g.items"
          :key="item.key"
          type="button"
          role="tab"
          :aria-selected="item.key === modelValue"
          class="nav-item"
          :class="{ active: item.key === modelValue }"
          @click="$emit('update:modelValue', item.key)"
        >
          <span class="nav-icon" v-html="item.icon"></span>
          <span class="nav-name">{{ item.name }}</span>
          <span v-if="item.badge" class="nav-badge">{{ item.badge }}</span>
        </button>
      </div>
    </div>
  </aside>
</template>

<script setup>
import { computed } from 'vue'
import { TOOL_TAB_NAME } from '../../utils/toolTerms'

const props = defineProps({
  modelValue: { type: String, required: true },
  chapterCount: { type: Number, default: 0 },
  // R37：设定档案入口随 author_archive 开关显示/隐藏
  authorArchive: { type: Boolean, default: false },
  // R41：创作资产包入口随 asset_pack 开关显示/隐藏
  assetPack: { type: Boolean, default: false },
  // R42：发布导出/复盘入口随 export_preset / export_review 开关显示/隐藏
  exportPreset: { type: Boolean, default: false },
  exportReview: { type: Boolean, default: false },
})
defineEmits(['update:modelValue'])

// SVG 线性图标，stroke=currentColor，激活态自动变金色
const ICONS = {
  chapters: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2 4h6a4 4 0 0 1 4 4v12a3 3 0 0 0-3-3H2z"/><path d="M22 4h-6a4 4 0 0 0-4 4v12a3 3 0 0 1 3-3h7z"/></svg>`,
  outline: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg>`,
  world: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>`,
  assistant: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>`,
  agent: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="2"/><circle cx="12" cy="14" r="2"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1"/></svg>`,
  tools: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>`,
  health: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12h4l2-5 4 10 2-5h8"/><circle cx="12" cy="12" r="0" /><path d="M9 3h6"/></svg>`,
  facts: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15.5 14"/></svg>`,
  graph: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="12" cy="18" r="2.5"/><path d="M8.2 7.2 10.8 16M15.8 7.2 13.2 16M8.5 6h7"/></svg>`,
  plan: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M8 4v16M3 10h18"/><circle cx="14" cy="15" r="1.6"/></svg>`,
  archive: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="5" rx="1"/><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9"/><path d="M10 13h4"/></svg>`,
  asset: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 8 12 3 3 8l9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/><path d="M12 13v8"/></svg>`,
  export: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>`,
}

const groups = computed(() => [
  {
    label: '写作主线',
    items: [
      { key: 'chapters', name: '章节', icon: ICONS.chapters, badge: props.chapterCount || '' },
      { key: 'outline', name: '大纲', icon: ICONS.outline },
      { key: 'world', name: '世界观', icon: ICONS.world },
    ],
  },
  {
    label: '更多设定',
    items: [
      { key: 'plan', name: '章节规划', icon: ICONS.plan },
      { key: 'facts', name: '剧情时间线', icon: ICONS.facts },
      { key: 'graph', name: '人物设定', icon: ICONS.graph },
      ...(props.authorArchive ? [{ key: 'archive', name: '设定档案', icon: ICONS.archive }] : []),
      ...(props.assetPack ? [{ key: 'assets', name: '创作资产', icon: ICONS.asset }] : []),
      ...((props.exportPreset || props.exportReview)
        ? [{ key: 'export', name: '发布导出', icon: ICONS.export }] : []),
    ],
  },
  {
    label: '智能',
    items: [
      { key: 'assistant', name: '小墨AI', icon: ICONS.assistant },
      { key: 'agent', name: '创作角色', icon: ICONS.agent },
      { key: 'health', name: '全书体检', icon: ICONS.health },
      { key: 'tools', name: TOOL_TAB_NAME, icon: ICONS.tools },
    ],
  },
])
</script>

<style scoped>
.pd-nav { display: flex; flex-direction: column; gap: 16px; }
.nav-group-title { font-size: 12px; color: var(--muted); letter-spacing: .08em; margin-bottom: 6px; padding-left: 12px; }
.nav-list { display: flex; flex-direction: column; gap: 2px; }

.nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 8px 12px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-soft);
  font: inherit;
  font-size: 14px;
  text-align: left;
  cursor: pointer;
  transition: background-color .15s ease, color .15s ease;
}
.nav-item:hover { background: var(--indigo-soft); }
.nav-item.active {
  background: var(--indigo);
  color: #e9e4d2;
}
.nav-item:focus-visible { outline: 2px solid var(--gold-line); outline-offset: 1px; }

.nav-icon {
  width: 18px;
  height: 18px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  opacity: .65;
}
.nav-icon :deep(svg) {
  width: 18px;
  height: 18px;
}
.nav-item.active .nav-icon { opacity: 1; color: #f0e2b6; }

.nav-name { flex: 1; line-height: 1.3; }

.nav-badge {
  font-size: 11px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.nav-item.active .nav-badge { color: rgba(233,228,210,.6); }

/* 窄屏降级为横向滚动 */
@media (max-width: 900px) {
  .pd-nav { flex-direction: row; gap: 20px; overflow-x: auto; padding-bottom: 4px; }
  .nav-group { flex: 0 0 auto; }
  .nav-list { flex-direction: row; gap: 6px; }
  .nav-item { flex: 0 0 auto; width: auto; padding: 8px 12px; }
  .nav-name { display: none; }
  .nav-badge { display: none; }
}
</style>
