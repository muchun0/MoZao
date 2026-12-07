import request from './request'

export const getChapters = (pid) => request.get(`/projects/${pid}/chapters`)
// 手写入口：新建一章空白正文（source=user，AI 批量不会覆盖）
export const createChapter = (pid, data = {}) => request.post(`/projects/${pid}/chapters`, data)
// R12 章节质量总览：一次性取各章选中版本的质检摘要（只读，不逐章读版本）
export const getChapterQualityOverview = (pid) => request.get(`/projects/${pid}/chapters/quality-overview`)
// 档1 上游过期标记：读时推导各章基于的大纲/世界观版本是否落后（只读）
export const getChapterStaleness = (pid) => request.get(`/projects/${pid}/chapters/staleness`)
export const getChapter = (pid, no) => request.get(`/projects/${pid}/chapters/${no}`)
export const updateChapterContent = (pid, no, data) => request.put(`/projects/${pid}/chapters/${no}`, data)
// REQ-章节版本化：章节版本列表 / 选择版本 / 删除版本
export const getChapterVersions = (pid, no) => request.get(`/projects/${pid}/chapters/${no}/versions`)
export const selectChapterVersion = (pid, no, v) => request.post(`/projects/${pid}/chapters/${no}/versions/${v}/select`)
export const deleteChapterVersion = (pid, no, v) => request.delete(`/projects/${pid}/chapters/${no}/versions/${v}`)
// R39 多版并行：同一 group_id 的候选版本组（开关关闭时后端 404）
export const getChapterVersionGroup = (pid, no, groupId) =>
  request.get(`/projects/${pid}/chapters/${no}/versions/group/${groupId}`)
// R39 文风指纹 / 漂移（确定性只读，开关关闭时后端 404）
export const getStyleFingerprint = (pid) => request.get(`/projects/${pid}/style/fingerprint`)
export const getStyleDrift = (pid, fromCh, toCh) =>
  request.get(`/projects/${pid}/style/drift`, { params: { from_ch: fromCh, to_ch: toCh } })
// R1 按此改：对单条改稿建议做定点局部改写（只替换命中段落，新增版本并设为当前）
export const rewriteChapterIssue = (pid, no, data) => request.post(`/projects/${pid}/chapters/${no}/issues/rewrite`, data)
// R14 单章重检：对指定版本补做质检（默认幂等复用已有结果，force=true 才重跑）
export const recheckChapterQuality = (pid, no, data) => request.post(`/projects/${pid}/chapters/${no}/quality-check`, data)
export const getOutline = (pid) => request.get(`/projects/${pid}/outline`)
export const saveOutline = (pid, data) => request.put(`/projects/${pid}/outline`, data)
export const getWorld = (pid) => request.get(`/projects/${pid}/world`)
export const saveWorld = (pid, data) => request.put(`/projects/${pid}/world`, data)
export const getLock = (pid) => request.get(`/projects/${pid}/lock`)
export const setLock = (pid, data) => request.put(`/projects/${pid}/lock`, data)
export const getOutlineCandidates = (pid) => request.get(`/projects/${pid}/outline/candidates`)
export const applyOutlineCandidate = (pid, index) => request.post(`/projects/${pid}/outline/candidates/${index}/apply`)
// R38 体裁模板 / 节奏带 / 大纲结构校验
export const getOutlineTemplates = (pid) => request.get(`/projects/${pid}/outline/templates`)
export const getOutlinePacing = (pid, params) => request.get(`/projects/${pid}/outline/pacing`, { params })
export const runOutlineLint = (pid, data = {}) => request.post(`/projects/${pid}/outline/lint`, data)
export const ignoreOutlineIssue = (pid, iid, data) => request.post(`/projects/${pid}/outline/lint/${iid}/ignore`, data)
export const applyOutlineIssue = (pid, iid) => request.post(`/projects/${pid}/outline/lint/${iid}/apply`)
export const appealChapterIssue = (pid, no, data) => request.post(`/projects/${pid}/chapters/${no}/appeal`, data)
export const getAppeals = (pid) => request.get(`/projects/${pid}/appeals`)
export const overturnAppeal = (pid, appealId) => request.post(`/projects/${pid}/appeals/${appealId}/overturn`)
export const importOutline = (pid, data) => request.post(`/projects/${pid}/outline/import`, data)
export const expandSelection = (pid, data) => request.post(`/projects/${pid}/expand-selection`, data)

// 产物级版本库（阶段 1C，TECH §10.1）：outline/world 版本列表 / 选择版本 / 切换影响范围
export const getProductVersions = (pid, kind) => request.get(`/projects/${pid}/products/${kind}/versions`)
export const selectProductVersion = (pid, kind, v) => request.post(`/projects/${pid}/products/${kind}/versions/${v}/select`)
// 切换影响面：选择某版后哪些章会与上游不一致（只读评估，不写盘）
export const getVersionSelectImpact = (pid, kind, v) => request.get(`/projects/${pid}/products/${kind}/select-impact`, { params: { v } })
// 两版只读评审（REQ-版本对比与推荐）：chapter 需 chapter_no
// 返回审校/评审两视角的评论（引用原文 + 好在哪 / 问题定性 + 具体改法），
// 不再是 git 式的行级增删
export const getVersionReview = (pid, kind, v1, v2, chapterNo) =>
  request.get(`/projects/${pid}/products/${kind}/versions/review`, { params: { v1, v2, chapter_no: chapterNo || undefined } })

// Plan 计划图（REQ-R24 P2）：门 1 分章约束卡 / 门 2 编辑 Base 前的影响预览
// getPlanGraph(pid, { view: 'cards'|'validate'|'diff'|'impact', ch, seed })
export const getPlanGraph = (pid, params) => request.get(`/projects/${pid}/plan-graph`, { params })
export const compilePlanGraph = (pid, data = {}) => request.post(`/projects/${pid}/plan-graph/compile`, data)
export const savePlanConstraint = (pid, data) => request.put(`/projects/${pid}/plan-graph/constraints`, data)
export const deletePlanConstraint = (pid, cid) => request.delete(`/projects/${pid}/plan-graph/constraints/${cid}`)
export const previewPlanImpact = (pid, entities) => request.post(`/projects/${pid}/plan-graph/impact-preview`, { entities })

// Agent 人设提示词（阶段 1C）：当前人设列表（懒快照 v1）/ 保存为新版本
export const getAgentPrompts = (pid) => request.get(`/projects/${pid}/agent-prompts`)
export const saveAgentPrompt = (pid, agent, text) => request.put(`/projects/${pid}/agent-prompts/${agent}`, { text })
