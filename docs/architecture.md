# 架构文档（docs/architecture.md）

> 目的：一次性沉淀项目整体架构，供 AI 助手与开发者在新会话中直接引用，**避免每次从头扫描代码推导架构**。
> 权威来源关系：本文件描述"结构/职责/依赖"；接口细节以 `API.md` 为准；业务与部署细节以 `WIKI.md`、`README.md` 为准；本文件只维护结构级信息，随代码大改同步更新。

## 1. 系统全景

**墨造 · AI 小说创作平台**：输入题材/创意，自动产出完整小说（调研 → 大纲 → 人物世界观 → 逐章正文 → 质检 → 导出），同时是**多用户 SaaS**（注册登录、按 AI 实际生成字数计费、代理分销、退款、站长后台）。验收口径是可读性与跨章一致性（判据见知识库《墨造 · 产品目标》），不看字数。

```
┌──────────────────────────── 前端 Vue3 (webapp/frontend) ────────────────────────────┐
│  views(Login/ProjectList/ProjectDetail/Admin) + components + api 封装 + stores      │
└───────────────────────────────────┬─────────────────────────────────────────────────┘
                                     │ REST API（同源部署，dist 由 FastAPI 托管）
┌───────────────────────────────────▼─────────────────────────────────────────────────┐
│                   Web 服务层 webapp/（FastAPI + MySQL）                              │
│  server.py(组装壳) ── core.py(核心层) ── routers/(按域 11 个模块)                      │
│  db.py / secret_encrypt.py / pricing.py / referral.py / mailer.py / logger.py        │
└───────────────────────────────────┬─────────────────────────────────────────────────┘
                                     │ 调用生成流水线（后台线程，任务可持久化/断点续跑）
┌───────────────────────────────────▼─────────────────────────────────────────────────┐
│                  生成核心库 novel_gen/（纯 Python，无 Web 依赖）                     │
│  llm/(Provider 抽象)  research/(调研)  pipeline/(六角色 agents + 记忆 + 编排)         │
│  store/(项目落盘/状态机)  export/(TXT/EPUB/DOCX/封面)                                │
└──────────────────────────────────────────────────────────────────────────────────────┘
        产物落盘：projects/<项目>/（JSON 中间产物，断点续传权威源）
                  output/（成品）+ MySQL mozao（用户/余额/订单/skills）
```

**依赖方向**：`webapp` → `novel_gen`（core.py 通过 `_open_pipeline` 创建 `NovelPipeline`）；`novel_gen` 内部 `pipeline` → `llm`/`research`/`store`；`export` 独立。**novel_gen 不依赖 webapp**，可独立测试（mock provider 离线跑通）。

## 2. 模块划分与职责

### 2.1 novel_gen/（生成核心库）

| 模块 | 职责 | 关键文件 |
|---|---|---|
| `llm/` | LLM Provider 抽象：DeepSeek / 豆包(火山方舟) / OpenAI / mock；工厂创建；`base.py` chat 为模板方法（自动埋点 + 成本防护挂载）；`usage.py` Token 用量统计；`json_parse.py` LLM 输出 JSON 容错解析（§11.7 统一健壮封装，pipeline 各解析点收敛于此）；**R43** `redact.py` 为唯一出口包装层（正则+词表+占位符+contextvar 映射，`factory.create_llm` 在档位非 off 时返回 `RedactingClient`，正常/重试/降级同走此层，异常即拦截） | `base.py`、`factory.py`、`providers.py`、`usage.py`、`json_parse.py`、`redact.py` |
| `research/` | 调研阶段：内置知识库 `knowledge_base.json` + 可选联网搜索（博查/Serper）→ LLM 提炼共性报告；**P0-3 拆书库回流**：读取 store 的 `teardown_material.txt`（webapp 调研前写入的同题材爆款拆书条目）并入调研素材 | `research.py`、`sources.py`、`schemas.py` |
| `pipeline/` | 生成流水线核心：多智能体编排 + 记忆系统 + 编辑质检 + 防重复 + 模板 | 见 2.2 |
| `store/` | 项目落盘、状态机、断点续传、进度统计；`schemas.py` 的 `World` 含 `world_reveals`（世界观阶段揭示计划，跟随主角视角）；**P2** `ProjectStore` 新增场景落盘（`scenes.json` 分章场景清单+状态，供回看/编辑/复用）、`teardown_material.txt`（P0-3 拆书库回流素材）；**REQ-双锚** `teardown_style_anchor.txt`（题材文风锚，webapp 写/novel_gen 读）；`Chapter.user_edited`（用户编辑保存=人工修订标记，个人风格锚来源）；**REQ-借鉴webnovel A/B** `chapter_commit.json`（章节统一提交记录：pending/committed/incomplete + 失败项）+ `projection_log.jsonl`（投影一致性日志，JSONL 原子写）；**REQ-章节版本化（2026-10-16）** `chapter_versions.json` 版本索引（每章 versions/selected/history）+ `chapters/<no>/v<k>.json` 历史版本存档——`save_chapter` 追加版本语义（内容相同幂等不追加、不同则存档旧 HEAD 追加新版、每章上限 15 淘汰最旧且 HEAD 不淘汰；`quality` 质检结果写入版本 history、`promote=False` 候选版本只存档不顶 HEAD）、`load_chapter_version`/`list_versions`（透传 quality）/`select_version`（回退=复制回 HEAD，用户选择置 `user_managed`）/`_auto_select_best`（未用户管理时自动选 score 最高版）/`delete_version`（selected 不可删），`chapters/<no>.json` 继续作当前选中版本（HEAD），`load_chapter`/`list_chapters` 对外行为不变；**档2（2026-11-09）** `save_chapter(..., prev_chapters=None)` 把章节级依赖写入该版 `upstream.prev_chapters`（未显式传入时沿用本章当前选中版本的记录），同源同文件、不新建状态文件 | `project.py`（`ProjectStore`）、`schemas.py` |
| `export/` | 多格式导出 + AI 封面 | `book_formats.py`（TXT/EPUB/DOCX，R42 增 `build_plain_export` 纯文本门面）、`cover.py`、**R42** `presets.py`（版式预设加载/应用）、`bundle.py`（发布包 zip）、`export_presets.json`（内置平台预设） |
| `assets/` | **R41 创作资产包（2026-12-08）**：`pack.py`（`.mzpack` manifest 序列化/schema 校验 + zip 安全解包：路径穿越/解压炸弹/符号链接拒绝，公共函数供 R42 复用；R42 增可选 `pattern` 白名单参数、默认行为不变）、`distill.py`（从书沉淀风格/设定/伏笔/术语四类快照，纯 novel_gen 零 webapp 依赖） | `pack.py`、`distill.py` |
| `utils/` | 工具：章节切分、数据迁移、路径、纯文本算法（`text.py` 最长公共子串，§11.2 单一权威源） | `chapter_splitter.py`、`migrate.py`、`paths.py`、`text.py` |
| `config.py` | 配置加载（YAML + 环境变量补 Key）；`AgentGuardConfig` 生产级加固配置（模块0）；**功能开关注册表 `FEATURE_FLAGS`**：开关默认值唯一事实来源，按 memory/writing/review/guard 模块分组，store 的 save/load_config 注册表驱动自动落盘；2026-10-28 词表换LLM 批次一 +4（`llm_semantic_beats`/`llm_semantic_beat_gate`/`llm_semantic_scene_events`/`llm_semantic_mechanism`，默认开）；**R34 批次 0** 预注册 R35–R43 共 15 个新开关（默认全关） | — |
| `safety.py` | 输入防护（模块3）：Prompt 注入检测/System 清洗/输出合规校验（纯函数） | — |

> 注意：README 旧文中提到的 `novel_gen/cli.py`、`__main__.py` 已不存在；当前产品入口为 Web 端 `run_web.py`。

### 2.2 novel_gen/pipeline/（生成流水线，核心中的核心）

| 文件 | 职责 |
|---|---|
| `manager.py` | `NovelPipeline`：阶段编排（调研→大纲→质检→人物→逐章→导出）、风格注入 `_with_stylist`、断点续跑；**校验合并**（REQ-token优化 P1-5）：`_run_verify` 默认 `verify_combined_prompt` 一次调用输出 consistency/reader/editor 三类（verify_combined=False 回退原 3 连调用），一致性校验频率 `verify_every` 默认 5；**P0-1**：实例化 `ReaderAgent` 为正式角色成员，`_run_verify` 把其 persona（reader.md + reader 专属技能）注入读者视角检查（不增调用数）；`_build_setting_cards` 幂等接入分章设定卡索引；**REQ-chapter-design 一期**：`_build_chapter_design`（world+outline 齐备后幂等构建逐章设计卡，失败降级不注入）+ `_backfill_pacing`（大纲复用短路/扩写路径幂等补齐 key_nodes/volume_pacing/emotion_curve；根因：扩写路径从不跑 pacing.plan_outline 致三字段真实数据全空，plan_outline 本身只补缺失不覆盖）；`_parse_json_obj` 容错解析；P2-2 全书终审 `_run_final_review`（resume/done 后，异常降级不阻塞导出结算）、编辑审稿 churn 落 trace；**REQ-借鉴webnovel A** `_commit_after_chapter`（章末 4 个分散入账收敛为一次统一提交，落基线/失败留痕/幂等/投影日志，开关 `chapter_commit`，False 回退原分散调用、行为不变）；**REQ-双锚** 章节扩写循环注入个人旧稿锚（`extract_personal_anchor`）+ 题材锚（store 文件） |
| `orchestrator.py` | 架构总控 `Orchestrator`：任务拆解、**阶段门禁 StageGate**（产出→准出校验→不合格自动重生成≤N轮→超限仲裁放行）、跨模块冲突仲裁（主题>人物>世界观）；`manager.run_world/run_outline` 接入门禁（mock provider 默认跳过，保持离线行为一致） |
| `validator.py` | 独立第三方逻辑校验 Agent `LogicValidator`：5 类专项校验（设定一致性/人物OOC/主线偏移/重复情节≤5%/伏笔完整性）+ 机制卡校验；2026-10-28 词表换LLM 批次一改可 LLM 语义判定 `llm_semantic_mechanism`，失败回退信号词表；**REQ-通用机制类型适配**：经 `mechanism_types.resolve_types` 按七类分派——`numeric_panel` 走原三要素流程（行为零变化）、旧书 legacy 路径保留，`rule_set` 走条款四要素/编号去重校验 `_check_rule_set`，非 `ability` 不强制金手指五要素，基线缺失提示仅数字面板触发；输出分级问题清单，供 StageGate 与质量报告复用 |
| `mechanism_types.py` | **机制类型注册表（REQ-通用机制类型适配，纯函数零 LLM）**：七类 `numeric_panel`/`power_level`/`rule_set`/`ability`/`contract`/`temporal`/`none`；`normalize_types`/`has_type`/`infer_types_from_world`/`resolve_types`（显式类型优先 → 字段启发推断 → none 兜底），生成端/校验端/注入端/质检统一判定入口 |
| `issue_triage.py` | 问题分级模型 `IssueItem`（fatal/major/minor）+ triage/has_fatal/sort 纯函数 |
| `report.py` | 成果整合：全书完成后落盘 4 份设计文档（核心设定册/全本骨架大纲/节奏执行手册/质量校验报告）到 `projects/<id>/design/`，失败降级不阻塞；能力规则说明书章节仅 `goldfinger_rules` 非空时渲染（REQ-通用机制类型适配） |
| `agents/base.py` | Agent 基类（人设/技能注入 prompt 的统一入口） |
| `agents/researcher.py` `architect.py` `writer.py` `reviewer.py` `reader.py` `stylist.py` | 六角色：调研 / 三级大纲+人物世界观+时间线（`OutlineGenerator` 生成后按分卷区间回填 `volume_no`；世界观产出 `world_reveals` 阶段揭示计划）/ 逐章正文（叠加 Stylist 人设）/ 一致性·逻辑·合规审校 / 读者视角 / 风格师（写作风格角色：人设+挂载技能） |
| `agents/theme_character.py` `world_rules.py` `pacing.py` | 生产层细分（REQ）：主题与人物 Agent（主题命题/三层冲突/主角弧光/配角动机）/ 世界观与规则 Agent（世界观/金手指五要素/设定禁忌）/ 节奏与伏笔 Agent（关键节点/分卷节奏/伏笔回收闭环）；`ArchitectAgent` 收敛为骨架生产者并编排三者；**P0-2 接线**：architect 编排时把三者 persona（角色 prompt + 专属技能）分别注入 WorldGenerator（theme+rules）/OutlineGenerator（pacing），使细分角色要求真正进入 LLM 生成阶段（此前未读取，完全不生效） |
| `agents/opening.py` `ending.py` | **P1 新增两个专项 Agent**：开篇 Agent（黄金三章强开篇设计——第1章立主角+冲突点燃/第2章冲突升级+主动选择/第3章小闭环+强钩子，回填前三章 core_event/goal，architect.run_outline 编排）+ 结局 Agent（终局设计卡——终局状态/主题落点/主角最终选择/人物归宿/基调，写入 world.ending_card，architect.run_world 编排，末几章写手按此收束防烂尾）；二者均继承 BaseAgent 挂专属技能（opening→outline 阶段、ending→outline/world 阶段） |
| `agents/dialogue.py` | **P2 对白 Agent**：聚合全书人物 speech_style 生成对话风格指南（口吻区分+节奏规则），写回 world.dialogue_guideline，architect.run_world 编排，memory 强约束区注入正文生成；确定性聚合（零 LLM、不增 token 调用数），挂 dialogue 专属技能 |
| `outline_genre.py` | **R38 体裁模板（2026-12-07，纯配置驱动零 LLM）**：`genre_templates.json` 提供 7 套模板（小说三幕/起承转合/英雄之旅、非虚构金字塔/黄金圈、AIDA、通用四步法）与唯一 `function_enum`；加载时做 schema 校验（chapter_fields 白名单、节拍比例和≈1、function 必须在枚举内），不合法模板跳过、显式选用 400；`apply_template` 只补每章 `function`（与 core_event 并存，不覆盖其它字段）；模板为空时提示词逐字不变 |
| `outline_lint.py` | **R38 大纲结构校验（2026-12-07，规则零 LLM + 至多一次语义审读）**：确定性规则覆盖分卷时间序、关键节点越界、章功能连续重复、伏笔只埋不收/回收章不可达；规则命中 ≥3 条时不再调模型；语义审读只找人物动机断裂/世界观冲突，失败降级为规则结果；每条问题带稳定 iid、章号、字段与修正方向 |
| `agents/prompts/*.md` | 各角色专属提示词（修改角色行为改这里） |
| `memory.py` | 长文一致性：设定库（世界观/人物卡/伏笔）+ 最近 N 章摘要回填 + L4.5 近章正文直读（P0-1，默认 1200 字）+ L1.5 人物当前状态注入（P0-2）+ L1.6 世界状态承接（REQ-章内自洽：上一章机制数字/生死/物品/时间/事实，账本章号<当前章才注入）+ 配角动机卡注入出场人物区 + **分章设定卡子集注入**（REQ-token优化 P1-1：有 `setting_cards.json` 时按章只注入命中人物/生物/地点/势力/伏笔，空列表=命中无项不注入、索引缺失/关闭回退全量；强约束区机制卡/主题/弧光/金手指/禁忌/时钟永不裁剪）+ 世界观**跟随主角视角分层注入**（有 `world_reveals` 时：已揭示进普通区、未揭示进强约束区禁剧透；无则回退全量注入）+ **P1 物品卡/等级体系卡/结局卡进强约束区**（物品卡防万能工具、等级体系防战力崩坏、结局卡约束末几章收束方向）+ **P2 术语统一卡/对话风格进强约束区**；**REQ-通用机制类型适配**：强约束区机制卡按类型分派——`rule_set` 规则条款卡、`ability` 能力规则说明书（仅 gf 非空）、`numeric_panel` 机制初始值基线卡，其余类型对应块不注入，不再对规则怪谈/契约/无机制书硬凑五要素 |
| `setting_cards.py` | **分章设定卡索引**（REQ-token优化 P1-1，纯 Python 前置确定性脚本）：world 落盘后构建 `projects/<id>/setting_cards.json`——出场人物沿用 `memory.predict_appearing_chars` 预测，生物/地点/势力/伏笔按「名称直判（本章 goal/core/出场人物名含其名）+ 关键词包含」双条件匹配；manager 幂等接入（world 后 + 惰性两种路径），构建失败/关闭静默降级全量注入 |
| `archive_index.py` | **R37 设定档案索引投影（2026-12-07，纯读）**：把 `world.json` / `canon.terms` / `chapter_state.json` / 事件流 / `materials/*.json` 投影为 `projects/<id>/archive_index.json`（分组/别名/首末章/来源/风险），只读缓存、可重建且两次一致；`rebuild_after_chapter` 供 webapp 章末钩子调用，开关 `author_archive` 关闭时为空操作；**不参与生成、不写权威源** |
| `consistency_alerts.py` | **R40 写作期一致性告警只读投影（2026-12-07）**：按章把既有判定投影成告警——复用 `book_facts.BookFacts`（内部 `state/conflict_rules`）、`plan_graph.diff`、`consistency_report`（章节质检/全书校验）、`reader_ledger` 伏笔状态机与 `state/graph.validate`；只做**按章过滤 / 严重度分级 / 双端原文定位 / aid 去重**，不新增判定算法、不落告警快照。`aid_hash = sha1(kind+章号+规范化证据)`；误报落 `projects/<id>/alert_ignored.json`（原子写、按 aid 幂等）；`build_impact` 以 `chapter_staleness` 为唯一影响面口径（graph/plan 只补原因）；`build_memory_preview` 直接调用生成期 `Memory.build_context` 返回块结构；拒绝清单委托 R36 `record_rejection(scope="consistency")` |
| `chapter_design.py` | **章级设计卡**（REQ-chapter-design 一期，纯 Python 前置确定性、零 LLM）：从章级 conflict/emotion（真未接线高价值主源，60-150 字优质文本）+ `World.conflict_matrix` 三层标尺派生逐章 A1–A7（目标/冲突核心与升级阶梯/关键转折/情绪落点/出场角色+戏份+20 种开放关系模板/对白功能），落 `projects/<id>/chapter_design.json`（唯一权威源，幂等）；stages.write 在 memory_context 组装区（仿章末钩子块）注入 `render_block`，覆盖场景/整章/回退整章三写章路径；已在 memory.build_context 注入的 theme_proposition/protagonist_arc/character_motives 等不重复造块；`reconcile_event_ledger` 事件应发生 vs 已消费对账（弱覆盖只 warning） |
| `character_state.py` | 人物动态状态快照（P0-2）：每章后确定性出场记录 + 可选 LLM 状态细节抽取（`_should_llm_extract` 按 `state_extract_frequency` 抽取，**默认每章 1 次 LLM**（2026-11-16 起；原 3/5 章抽样会让快照停在旧章）），失败静默降级，写入 character_states.json |
| `chapter_state.py` | **章内/章间状态账本**（REQ-章内自洽与机制账本）：章末/场景状态抽取（机制数字/人物生死/物品归属/时间锚点/已发生事实），LLM 主抽取（`_should_llm_extract` 按 `state_extract_frequency` 抽取，默认每章）+ 确定性面板正则兜底 + **已发生事实跨章累积**（`_carry_facts`，去重、保留最近 30 条；老账本有 facts 但本章无新增时也写盘，保证章号单调前进） + 失败降级；manager 写章循环落 `chapter_state.json`，stages 场景级生成逐场景累积「已推进状态」注入后续场景（防面板数字漏减、角色死而复生、物品归属错乱）；**P0-3 面板数字确定性闭环**（2026-10-09 生成端第三轮）：`panel_baseline_dict`/`panel_direction_violations`/`panel_numbers_sequence` 零 LLM 方向校验（次数/剩余只许递减、0→N 子时重置放行；蚀化/进度只许递增），供 stages 防线4 基线注入+带错重试（治面板账本崩坏）；**2026-10-17 机制数字软提示与通用化**：移除死亡信号词表/因果校验/蚀化跨章累计，`panel_direction_violations` 方向规则改读设定账本派生的 `mechanism_field_registry`（支持加点/升级等非死亡型机制方向），保留字段白名单 + 链式账本 + 章末 LLM 抽取作弱基准；**REQ-通用机制类型适配**：规则状态槽位 `current_instance`/`rules_active`/`rule_events` 跨章累积（生效条款并集去重、规则事件去重追加、副本旧值兜底），`active_rules_for_instance` 按 global/character:/ability:/instance: 作用域过滤，承接规则怪谈条款一致性 |
| `reader_ledger.py` | **读者体验层叙事账本**（REQ-reader-ledger 二期，确定性零 LLM）：三块同构账本——①读者认知三态（`reader_knowledge.json`：known 已揭真相不得当秘密 / waiting 伏笔挂起须推进 / misbelief 反转前误认不得剧透）；②伏笔承诺状态机（`foreshadow_commitment.json`：planted→due_soon(临期)/overdue(超时)/revealed(回收)，回收判定=reveal_ch 后正文命中 name/content 子串）；③爽点配额（`payoff_quota.json`：题材 power/lite 配置爽文 3/10、非爽文 5/15，基于 outline emotion/tag/key_nodes 校验章级节奏，未达注入软提示）。stages.write 拼 outline 块后注入 `memory_context`（场景/整章两路径同吃），manager 写章循环章末钩子 `_update_reader_ledger` 推进；总开关 `reader_ledger=False` 全跳过，异常 logger.exception 降级空串不阻塞 |
| `chapter_ledger.py` | **章后账本同步（2026-11-09）**：`record_mechanism_state`（零 LLM 机制账本，生成与改写共用）+ `sync_after_rewrite`（R1 局部改写结算后同步摘要/场景标脏/机制账本/章末四账本），失败只留日志不抛出；`write_chapter_state_guarded` 是 `chapter_state.json` 的唯一写入口——章号倒退跳过覆盖并 warning 留痕，返回 written/skipped_backward/skipped_empty。章末统一提交入口为 `NovelPipeline.commit_chapter_ledgers(no, force, source)`，由 CLI `resume()` 与 Web 写章链路共同调用；**档2（2026-11-09）** `sync_after_rewrite` 同时作为章节版本切换（`select_chapter_version`）的唯一账本同步入口，不复制逻辑 |
| `chapter_staleness.py` | **章节上游过期标记（档1，2026-11-09，只读零 LLM 零写盘）**：以 `chapter_versions.json` 当前选中版本的 `history[].upstream` 为唯一事实，读时与 outline/world 选中版本比对，输出 fresh/stale/unknown + 逐维差异与汇总区间；无 upstream 的存量章一律 unknown（不伪造 fresh）；不新建状态文件（避免第二权威源）。**档2（2026-11-09）前文重写传播**：`upstream.prev_chapters=[{ch,v}]` 中任一章当前 `selected` ≠ 记录值即判 stale（`reason.prev_rewrites` + `stale_causes` 含 `prev_chapter`，可与 outline/world 成因并存），缺失该字段的存量章：已知维度明确不一致仍判 stale，仅维度全一致时才判 unknown（2026-11-09 口径修正） |
| `stale_guard.py` | **生成前一致性门禁（档3，2026-11-09，纯函数零 LLM 毫秒级）**：`guard_staleness` 复用 `chapter_staleness.build_chapter_staleness`，只读大纲章数与版本索引、不读正文；设目标章集合 T、全书 stale 集合 S，仅当存在 c∈S 且 c<max(T) 且 c∉T 时返 409（detail 含受影响区间 / `regenerate_from` / 两种成因 / 两个出口），从过期章起向后重写放行，unknown 不参与拦截。插入在 `webapp/generate_service.py::start_agent_run` 的占槽 / 每日计数 / 计费之前（409 不产生任何计费侧副作用）；`allow_inconsistent=true` 放行并把 stale 章号透传记忆装配（L4 摘要加「基于旧版第X章」前缀）与 `chapter_versions.json` 的 `upstream.unstable`。开关 `stale_gate` |
| `state/` | **书级状态层（REQ-R21 M1 / R22 M2 / R24 G0'–G1'）**：`events.py` 事件流 append-only（`ev_ch{2-3}_s{2}_{3}[_r{02}]`、重写章按 `next_revision()` 另立一版、`supersede_revision()` 写 `supersede.json` 侧车只隐藏不删行）+ `consumption.json` 消费水位；`foreshadow.py` 伏笔五态唯一源；`conflict_rules.py` 五类确定性规则只报不修（`death_state`/`item_owner` 在 `state_graph_v2` 打开时改读 Canon 图）；`views.py` R22 四视图只读投影（`state_graph` 开关）；`graph.py` R24 Canon 事实图——7 类节点 / 6 类边、**无证据不建边**、时间维（`valid_from_ch`/`valid_to_ch` 按逐章 `items` 归属表压变化点、`at_ch` 视图只给当章有效边）、主体归一（只认 `canon.terms` 已登记别名、≤20 条）、`validate()` 八类体检、`subgraph()`、`impact()`（受影响章节 + 未回收伏笔）、指纹不落盘；接口 `/book-facts/canon-graph?view=all\|validate\|entity\|subgraph\|impact`（`state_graph_v2` 默认关）；**R24 P0/P1（2026-11-17）**：`plan_graph.py` 计划图（可改、不判冲突）——`compile_from_outline()` 从大纲确定性命中人物/地点/物品编译分章约束（六 kind：`must_present/must_hold/must_locate/forbidden_present/must_resolve/must_advance`）+ `validate()` 结构校验 + `derive_constraints()` 写前派生（Plan + Canon holds + 死亡禁止 + 到期伏笔）+ `cap_must()` 每章 must ≤5（按价值排序：归属/禁止/伏笔 > 机制 > 出场/地点）+ `merge_blocks()` 与冲突提醒合并去重 ≤300 字符；`item_state.py` 为 items 结构化唯一口径（`{owner,state,evidence}` 三态，旧字符串包装不误读，**语义判断在写账本前的 LLM 抽取里做，图与规则只读字段不再猜**）；**R24 P2（2026-11-17）**：`plan_graph.py` 补 `cards()`（约束→门 1 可编辑卡，名称优先）/`upsert_constraint()`/`remove_constraint()`（手改卡 `source=manual`、id `cst_ch{N}_m{NN}` 避让）/`impact()`（Plan 侧反向索引）/`observe()`（逐章 `scenes[...].state` 优先、缺失退 `chapter_state`）/`diff()`（**三档判定**：`missing` must -5 不阻断、`violation` 命中 forbidden 阻断、`unplanned` 仅 info；未写章 `skipped=no_observation` 全零；本章无人物状态时人物类判定降 `unverifiable` 不扣分），新增 `routers/projects_plan.py` 5 个接口（`GET /plan-graph?view=all|cards|validate|diff|impact`、`POST /compile`、`PUT/DELETE /constraints`、`POST /impact-preview`，全受 `plan_graph` 开关 404 门控），前端新增「创作图」tab（`PlanGraphPanel.vue`：分章约束卡增删改 + diff 展示）与门 2（`WorldEditor` 保存前 `impact-preview` 二次确认） |
| `commit.py` | **章节原子提交 + 投影一致性（REQ-借鉴webnovel A/B，2026-10-16）**：`ChapterCommitter` 把 manager 章末 4 个分散入账（人物状态/章末机制/揭示执行/读者账本）收敛为一次统一提交——先落基线 pending、逐动作执行、失败即时 incomplete 留痕、全成功 committed、同章已提交则幂等 skip、开关关闭 disabled 直接依次调用；每次提交写 `projection_log.jsonl`；`check_projection` 扫描各派生视图（chapter_commit/chapter_state/reveal_status/foreshadow_commitment/payoff_quota/summaries/scenes/beat_gate/character_states/book_memory）覆盖章号，定位"哪个账本落后于当前章号"；命令行体检 `tools/projection_check.py <项目目录> [--up-to N] [--view ...]`（lagging 退出码 2）；总开关 `chapter_commit`（默认 True，False 回退 manager 原分散调用、行为不变）；对齐 WebNovel Writer 的「CHAPTER_COMMIT 驱动投影 + doctor 体检」，写与记分离 |
| `stages.py` | `ChapterWriter` 逐章正文：**场景级生成**（拆场景→逐场景→润色，高质量模式/≥2000 字普通模式）；**REQ-scene-plan-align 拆场景规划对齐大纲人物动线**：事件清单从大纲 `character_moves` 确定性派生（`_derive_events_from_moves` 切拍+因果合并至 2-4 事件，纯字符串零 LLM，开关 `scene_plan_align` 默认 True），`split_scenes_prompt` 注入事件硬骨架（模型只补 conflict/action/final_state），派生事件覆盖模型输出（同 id 结构化字段合并保留），场景 `scene_event_ref` 必须恰好覆盖派生 id 集合（不通过回退整章，整章路径仍注入派生事件）；moves 缺失/派生失败/开关关闭完整回退原 LLM 规划路径；派生模式下事件互斥用 desc 相似度兜底（防大纲拍重复，不做槽位检查防误杀递进拍）；**REQ-scene-plan-align §7.3 正文层防重演（2026-10-09）**：场景正文节拍序列登记 `done_beat_seqs` + `beats._beats_rewrite_detected` 比对（换措辞完整循环重演拦截，命中重试至多 2 次，仍重演回退整章 `_fallback_whole_chapter` 复用）；场景 prompt 注入 `event_progress` 事件进度硬约束（只推进本场景事件、禁提前消费后续事件）；行动表措辞改为"每场景只落实本场景事件相关行动"（防全章行动逐场景重复落实）；**生成端第二轮（2026-10-09）**：①场景 prompt 新增 `done_beats` 事前约束（已发生节拍序列注入后续场景，事后比对升级事前告知）；②防线3 触发条件三重叠加——`_beat_cycle_issues`（场景自身内部循环，堵场景1盲区）+ 整序列 LCS + `_beats_local_rewrite_detected` 局部子序列重合（重试稿压缩/插序逃逸兜底）；③`_fallback_whole_chapter` 生成后即时校验（情节级重演+字数超 1.35×目标→重试至多 2 次，注入重复节拍证据+压缩字数目标），不再把重演全部押给质检重写 |
| `beats.py` | **情节节拍序列（REQ-scene-plan-align §7.3 措施3/5，2026-10-09）**：`_extract_beat_sequence` 正文→归一化节拍序列（长词优先/去连续重复）、`_lcs_len` 最长公共子序列、`_beats_rewrite_detected` 场景重演判定（LCS≥4 且占比≥0.7）、`_beats_local_rewrite_detected` 局部子序列重合判定（已完成序列 4-7 拍子序列被复现 ≥0.8→局部重演，重试稿压缩逃逸兜底）、`_beat_cycle_issues` 整章情节级重演检测；stages 与 quality 共用，零 LLM 确定性 |
| `beat_gate.py` | **三期 F1 Beat 覆盖度门禁（2026-10-14，docs/REQ-beat-gate.md）**：`_split_plan_beats`（character_moves→逐拍）/`_char_bigrams`（停用字过滤的字符二元组）/`compute_beat_coverage`（拍内 bigram≥50% 命中=覆盖）/`assess_chapter`；纯确定性零 LLM，分级 pass(≥0.6)/warn([0.4,0.6))/fail(<0.4)/skip(无计划拍)；stages.write() 落盘后接线，结果落 `beat_gate.json`；检测+记录+提示，不新起 LLM 重写循环；**REQ-超长篇攻坚 S3.2/S3.1（2026-10-18，feat/req-longform-batch1）**：`loose` 去标点归一匹配（`_norm_for_loose`，缓解标点/近义假阴性）、章型白名单（`detect_chapter_type` 对话/过渡章 → `skip_chapter_type` 不卡 fail，治误伤）、节点分级（`priorities` P0/P1/P2，P2 不计分母）；默认 `loose=True`/`chapter_type="auto"`/`priorities=None` 向后兼容；开关 `beat_loose_match`/`beat_chapter_type`/`beat_node_priority` |
| `pending_commitments.py` | **章末承诺台账（REQ-超长篇攻坚 S3.1，2026-10-18）**：beat_gate 评估后确定性生成四类清单（committed 已兑现 / missed 漏兑现 / planted 新埋 / must_carry_to_next 下章必补）落 `pending_commitments.json`；`compensation_block` 有漏兑现才生成下章补偿块文本（无则空串=零 token），由 stages 在写章 prompt **最前部**注入（S1.3 Lost in the Middle：到期必兑现节点放 prompt 首部）；与 event_progress（场景内禁抢跑）正交，前者防提前消费、后者防漏兑现；开关 `pending_commitments`（默认 True，False 不读不写不注入） |
| `scene_inspector.py` | **三期 F2 场景体检（2026-10-14，对标 Sudowrite Scene Inspector）**：`inspect_chapter` 读时实时算 字数/事件推进(对照 scenes.json)/重复度(复用 `beats._beat_cycle_issues`)/章首承接(上章尾)/章末钩子兑现 5 维度，输出 `{dim,level,detail,suggestion}`；零新 LLM、单维度 try 隔离降级 |
| `review_summary.py` | 全书质量汇总（P0-3）：改稿问题类型分布 / 质检平均分 / 校验问题统计（纯函数，供 /review 接口聚合） |
| `editor.py` | 编辑质检（大纲后 9 维审稿，<7 分自动修正）；**diff 式修正**（REQ-token优化 P1-6）：`_revise_diff` 只输出 `{"updates":[{no,title?,intro?,goal?}]}`（max_tokens 4096→1200），`_apply_updates` Python 合并回原大纲，解析失败/关闭回退 `_revise_whole` 整章重出 |
| `reviser.py` | 单章重写/审校入口 |
| `repetition.py` | 防同质化常驻提示词、防重复 |
| `style_anchor.py` | 双锚风格锚定（REQ-双锚风格锚定）：个人旧稿锚 `extract_personal_anchor`（只抽 `user_edited` 章、限段限长）+ 题材锚组装 `build_teardown_anchor`（styles/takeaways/excerpts）+ 统一包装 `wrap_style_anchor`；`ChapterWriter`（stages.py）懒提取个人锚 `_personal_anchor` + 懒读 store 题材锚 `_teardown_anchor`，经 `personal_anchor`/`teardown_anchor` 参数注入 scene/chapter prompt——**覆盖正文生成、单章重写、从第 N 章重生成全部写章路径**；**REQ-超长篇攻坚 S2.1（2026-10-18）双锚开关治理**：题材锚 `teardown_style_anchor` 全路径 gate（默认关）+ **新增个人旧稿锚开关 `personal_style_anchor`（默认关）**——stages._teardown_anchor/_personal_anchor 与 manager 扩写路径均先判开关，关时一律传空不注入（默认路径零变化；个人锚此前无条件注入需受控） |
| `trace.py` | 全链路快照（模块1）：TraceSink 接口 + TraceRecorder（trace_id/project/user/scene 上下文，step_order 自增） |
| `guard.py` | 成本防护（模块2）：AgentGuard 循环次数/场景限次/累计 Token 阈值，超限抛 `AgentGuardError` 并留痕 |
| `quality/` | **章节质检三层体系（REQ-质检三层重构，2026-10-29）**：L1 确定性闸门（零 LLM 纯函数：字数/重复/合规/章内同句复读/面板数字/机制账本/摘要一致性/结尾/节拍重演/AI 痕迹统计）→ L2 多维评委（`reviewers/`：reader 读者体验 / plot 情节结构 / consistency 逻辑一致性 / prose 文风自然度，独立调用、temperature 受控、严格 JSON、失败降级 `available=False` 不阻塞）→ L3 聚合器（`aggregate.py`：两层 issue 合并去重、证据归一化跨层合并、维度归类、级别→维度权重→expected_gain 排序、生成改稿建议清单与维度快照）。门面 `checker.py` 的 `QualityChecker` 负责 `check()`/`ensure_quality()` 编排、确定性抢救、best 版本择优、自动重写与落库；**D-1 行为零变化**：旧倒扣 `score` 与门禁口径（无大改即 passed）本期不变，`dimensions.*.score`/`recommendations`/`layers` 仅作附加信号不接管总分；开关 `reviewer_layered`（总开关，False 回退重构前旧编排紧急路径）、`plot_reviewer`（默认关，显式开启；高质量每章、普通模式按 `plot_reviewer_every` 降频）。**二期（2026-11-01 质检语义复核）**：`consistency_review.py` 事件重复候选确定性复核闸门（零新增 LLM、纯函数、fail-open）——LLM 产出的「自相矛盾-事件重复」候选先经三信号判定（对话打断段 / 动作递进新细节 / 前动作未闭环），三信号齐全且无重演反向冲突才识别为「中断后续写承接」剔除，证据不足/信号不全/定位失败一律保留；旧内联 `_consistency_llm_check` 与新 `ConsistencyReviewer` 共用同一闸门与 d 排除条款常量；主链路 issue 统一补 `source`/`dimension`/`rule_id` 标注进 L3 聚合。历史能力沿用：定点重写（`_locate_problem_spans` 定位 ±200 字、<60% 局部重写拼回、无定位回退整章）、`auto_revised` 落 review.json、P0-7 记忆入账与 `_memory_block`（踩坑 Top-N + 数字修复回灌 + good 账本）、合规 structured 校验与 `compliance_rejected`、diag_feedback 诊断回喂、跨章同质软提示、hook_score 追更欲、规则一致性 LLM judge、面板 `numeric_panel` 门控。评委提示词外置 `agents/prompts/review/{reader,plot,consistency,prose}.md`；阈值常量集中 `constants.py`，纯文本工具集中 `text_tools.py`。**遗留债务**：checker.py 内旧确定性方法与三类重写方法尚未物理剥离到 `deterministic/` 与 `rewrite_support.py`（见 decisions.md 2026-10-29 记录），本期保持行为零变化、后续专项拆分 |
| `polish/` | **R36 分层润色（2026-12-07）**：`tiers.py` 三档契约与字符级差异分类器（L1 只允许标点/错别字/去重，L2 改动比例≤60%、L3≤85%，越界置 `out_of_tier` 由前端标红确认）；`rules.py` 确定性规则（错别字/全半角标点/连续重复词/口癖）与只读报告（段落级 AI 痕迹 + 章内复读），复用 `quality/text_tools` 与 `ai_taste` 词表（零 LLM）；`session.py` 会话 `polish/{ch}/s{k}.json` + 核销状态 + **`rejected.json` 唯一写入口 `record_rejection()`（R36 退回与 R40 误报共用）**，草稿由已接受条目实时派生、不存正文副本，`apply` 经 `store.inline_edit.apply_inline_text` 一次只写 1 版。提示词外置 `agents/prompts/polish/{l1,l2,l3,compress,expand}.md` |
| `compliance.py` | **合规红线纯函数**（REQ-门禁质检正向影响 P0-1/P0-2，2026-10-18）：`has_compliance`（type 含「合规-疑似违规内容」）/`compliance_categories`（rule_category 去重，旧格式 detail 反查大类兜底）/`compliance_education_block`（首次教育文本，指向内容不指向人）；零 LLM、失败降级空串；供 quality/stages 判定合规拒绝 |
| `diagnosis.py` | **质检诊断回喂纯函数**（REQ-门禁质检正向影响 P0-3，2026-10-18）：`suggest_for`（确定性维度→fix_suggestion/expected_gain，精确表+前缀表+AI痕迹兜底，已带建议不覆盖）+ `build_issue_block`（带建议质检问题块，reask 非盲重写）；供 quality._rewrite_whole 复用 |
| `book_memory.py` | **小说级记忆系统（P0-7，2026-10-10，docs/TECH-book-memory.md）**：`BookMemory` 五账本（设定 canon/事件 events/踩坑 pitfalls/经验 taste/好文风 goods）持久化 `book_memory.json`；质检出问题→`record_pitfall`（零 LLM、大改级、同章去重跨章累加）→`escalate` 同模式≥2次升级永久纪律（排除通用类）→`decay` 3章未复发降权；注入组装 `pitfall_block`（Top-N，重写/场景双措辞）+ `canon_block`（新名词规范/永久纪律/机制基线）+ `numeric_backfill`（方向违规→确定性修复指令）+ `record_event_consumed` 跨章事件消费 + `record_taste` 章节评分（最近 20 章）+ **good 账本（REQ-写作正向引导 5.6，2026-10-15）**：`record_good` 高分章（≥85 且无大改）段落自动入账 / `record_good_manual` 用户编辑保存（webapp 触发）免质检入账，按手法确定性分类（对话-潜台词/战斗-动作链/情绪-白描+点破/环境-物象白描/叙事-节奏），每类 ≤5 条、总量 ≤50、每条 ≤300 字；`good_block` 注入「本作写得好的片段（参考质感非内容来源）」供场景生成/重写双路径；开关 `book_memory=False` 全跳过（管线行为与 P0-5 一致）；供 stages（懒加载/5 处场景注入/回退整章）/quality（质检记录+重写注入）/webapp（编辑保存入账）复用 |
| `pitfall_contract.py` | **踩坑注入路径契约（唯一权威源，T02.5）**：`PATH_IDS` 六 path_id（`scene`/`fallback_whole`/`chapter_plain`/`rewrite_whole`/`rewrite_span`/`expand`）登记 `wired`/`channel`/`min_count` 口径；`contract_for()` 解析取样参数（一律来自 cfg：`book_memory_top_n` / `pitfall_inject_min_count`），注入侧 `pitfall_inject.build_injection` 与对账侧 `pitfall_reconcile` **双向读取**，任一侧写死字面量都会被 `params_conflict` 发现；未知 path_id 抛 KeyError 强制登记 |
| `pitfall_inject.py` | **踩坑注入统一入口（T02）**：`build_injection()` 经 `contract_for()` 取值，产出 `PitfallInjection`（block/patterns/params）在 `_write_body` 单一决策点生成、向场景/回退整章透传；`chapter_prompt`/`scene_prompt` 走独立 `book_pitfalls` 形参（移除 `memory_context` 走私） |
| `pitfall_reconcile.py` | **账本 vs 注入命中「对账」（T03）**：`reconcile_pitfall_injection()` 逐条比对账本 Top-N 是否真的出现在最终 prompt（字面 `str.count` 命中特征串），分级 L0/L1u/L1/L2/L3；`params_conflict`/`channel_conflict` 命中即 L2；L3 连续 3 章或单书累计 5 章 + `pitfall_reconcile_fail_fast=True` 才抛 `PitfallReconcileError`（默认关，非阻断）；零额外 LLM、异常 `logger.exception` 后返回 None；落盘 `pitfall_reconcile.jsonl`（2000 条上限） |
| `ai_taste.py` | AI 痕迹量化检测（P1-4）：确定性规则给分（连接词/情绪词/排比/段落雷同），只扣分不阻断；**2026-10-28 词表换LLM 批次二**：四维度（连接词堆砌/情绪词直白宣告/填充词口头禅/直白点破）可 LLM 语义判定（`llm_semantic_ai_taste` 默认开，整章 1 次），失败回退词表+统计；密度统计/排比/雷同/漂移量化（S2.4-L1）保持确定性 |
| `skills.py` | **技能统一注入管线**（REQ-技能统一）：`SkillAssembler` 统一采集 平台全局/平台角色/用户技能/项目快照（均读统一表 `skills`，source 区分 platform/user），按角色默认阶段（STAGE_BY_ROLE）过滤（技能 applicable_stages 空=全量）、统一清洗、产出 manifest（供 `agent_trace` 归因）；**P0-2**：STAGE_BY_ROLE 补 theme_character/world_rules/pacing 三 key、移除 validator 死配置（非 BaseAgent 不参与技能注入）；`agents/base.py` 与 `templates._skill_append` 均经此管线 |
| `templates.py` | 提示词模板组装；P2-3 动态模块随机化 `_pick_dynamic_module`（seed 可复现、相邻去重）；P2-1 风格范文锚定 `_style_reference`（截 3000 字，空则不注入）；P2-2 `final_review_prompt` 终审编辑；**P1** `opening_prompt`/`ending_prompt`（开篇/结局 Agent 任务提示词）；P0-1 `verify_combined_prompt` 支持 `reader_persona` 注入；**P2** 大纲 prompt（open/expand/continue）chapters 字段新增 `cliffhanger`（章末钩子）；**REQ-双锚** scene/chapter 注入题材锚（`teardown_anchor` 参数，开关 `teardown_style_anchor` 控制）、`expand_chapter_prompt` 补风格范文+个人锚+题材锚（弱约束，空不注入）；**REQ-scene-plan-align** `split_scenes_prompt` 新增 `moves` 骨架注入（非空=事件清单已由 character_moves 派生，第一步改为补字段、禁增删改写事件；空=原规划路径）；**§7.3 措施1** `scene_prompt` 新增 `event_progress` 事件进度硬约束（只推进本场景事件、禁提前消费后续事件完整流程）+ 场景衔接规则补"后续事件留给各自场景"；**生成端第三轮（P0-1/P0-3，2026-10-09）** `scene_prompt` 新增 `consumed_events`（已消费只许回响）/`upcoming_events`（后续禁提前消费）/`panel_baseline`（机制数字基线）/`panel_violations`（带错重试说明）四参数；**P0-4** `characters_action_fill_prompt` 单字段补全（只输出行动表数组）；**P0-7（2026-10-10）** `split_scenes_prompt` 新增 `book_canon`（设定账本注入）、`scene_prompt` 新增 `book_pitfalls`（本作历史错误注入块） |

### 2.3 webapp/（SaaS Web 服务）

| 文件 | 职责 |
|---|---|
| `server.py` | **组装壳**：导入注册路由 + 静态托管 `frontend/dist` + 启动入口（`python -m webapp.server` / `run_web.py`）。不写业务逻辑 |
| `core.py` | **核心层门面（组装壳，2026-10-28 拆分）**：FastAPI 实例/lifespan/CORS + 星号导入 6 个业务域子模块并统一再导出（`__all__ = [n for n in globals() if not n.startswith("__")]`），`from .core import *` / `from webapp.core import X` 导出面零变化；不再承载业务实现 |
| `core_runtime.py` | **运行时**：路径常量（BASE_DIR/PROJECTS_DIR/OUTPUT_DIR/WEB_DIR/_MAX_UPLOAD/_TASK_FILE）、`_RunHandle`（含 task_id）/`_RUNS`/`_LOCK`/`_GEN_SEMAPHORE`、槽位 `_acquire_slot`/`_release_slot`、任务持久化 `_mark_task`/`_clear_task`/`_resume_interrupted_tasks`（agent_run 分支延迟 import generate_service） |
| `core_models.py` | **Pydantic 请求/响应模型**：LLMReq…ChapterEditReq 全部请求模型（不含业务实现） |
| `core_auth.py` | **鉴权**：`_require_user`/`_require_admin`/`_check_project_access`/`_assign_legacy_projects`/`_public_user` + 登录限流 `_login_ratelimit`/`_record_login_fail` |
| `core_project.py` | **项目工具**：`_find_project`/`_list_projects`/`_cfg_to_dict`/`_resolve_llm`/`_server_api_key`/`_open_pipeline`（内含 `_apply_global_overrides` 后台开关覆盖）/`_project_use_user_llm`/`_user_llm_cfg`/封面工具/锁定 `_is_locked`/`_assert_not_locked`/摘要 `_regenerate_summary`/`_outline_diff`/`_guard_user_input`/`_backup_outline` |
| `core_settle.py` | **结算链（P0 资金）**：`_compute_settle`/`_settle_billing_mode`/`_settle_incremental`/`_settle_price`/`_settle_product`/`_commit_and_settle`/`_grant_consume_commission`；被测试补丁的 `_project_use_user_llm` 经 `from . import core` 延迟解析保留 monkeypatch 接缝 |
| `core_generate.py` | **生成线程**：注入 `_inject_teardown_material`（P0-3 拆书库回流）/`_inject_teardown_style_anchor`（REQ-双锚）/`_inject_user_memory`（用户级记忆库）+ `_distill_user_memory`；后台线程 `_run_generation`（含 start_from 从第 N 章重生成）/`_run_outline_only`/`_run_batch`/`_research_needed`；被测试补丁 helper 经 `from . import core` 延迟解析保留 monkeypatch 接缝 |
| `user_memory.py` | **用户级记忆库服务（跨书创作偏好继承）**：`UserMemoryService` 读写 `users/<uid>/user_memory.json`（偏好画像 preferences/跨书纪律 disciplines/个人文风锚 style_anchors/stats），`record_project_signals`（新书显式输入，按项目幂等）、`record_edits`（人工修订跨书锚，上限 30）、`distill`（书级 pitfalls/taste 蒸馏，全量重算式幂等）、`build_snapshot`（题材匹配过滤+上限裁剪→注入快照）、`summary/clear`；全部写路径零额外 LLM |
| `config_overrides.py` | **全局开关覆盖注入（REQ-后台开关管理）**：`apply_global_overrides(cfg)` 把 `sys_config` 实时值合并进 `NovelConfig`（顶层字段 + agent_guard 标量 + scene_limits），DB 异常回退快照/默认并 logger 留痕；生成链路（`core._open_pipeline`）与小墨AI 对话（`assistant/service.py`）共用，避免同一逻辑两处维护 |
| `inline_service.py` | **R25 内联写作服务（2026-11-18）**：生成 → 人工采纳两段式。生成 = 校验锚点/版本指纹 → `Memory.build_context` 组装上下文 → LLM 出候选 → 确定性校验（空/解释性/相似度>0.9）→ **按候选合计字数写 `settle.json kind=inline`（唯一计费点）** → 落 `inline_drafts.json`；采纳 = 校验记录/作废/过期 → `apply_inline_text` 一次事务内落版本，**不二次计费**。同 token 单飞（进程内事件）+ 项目内联并发 2 + 用户日频控；`_flag` 读 `sys_config`（未配行取默认） |
| `inline_prompt.py` | **R25 上下文与提示词（纯函数为主）**：复用 `Memory.build_context`（3 层 + 4 档）与风格锚/个人锚，超预算只截尾部；`parse_candidates` 过滤空串、解释性前缀、高相似度重复 |
| `polish_service.py` | **R36 分层润色编排（2026-12-07）**：`polish_tiers` 门控（关闭新接口 404、关闭态整章润色行为逐字不变）；三档 / 定向压缩扩写各一次模型调用，规则层零 LLM；选句只改区间内，`accept/reject` 幂等，`apply` 经既有写通道一次写 1 版；退回走 `record_rejection`；按模型生成字数 `settle_product(kind="polish")`；异常映射 400/404/409/422/500 |
| `outline_lint_service.py` | **R38 大纲模板/节奏/校验编排（2026-12-07）**：开关门控（模板/节奏走 `outline_genre_templates`，校验走 `outline_lint`）；节奏视图读时调 `PacingAgent.plan_outline` 幂等补齐并复用 key_nodes/volume_pacing/emotion_curve（零 LLM、不落盘、老项目空数据降级）；lint 结果原子写 `projects/<id>/outline_lint.json` 并绑定大纲内容签名（同版本缓存、过期 409）；ignore 只记录原因，apply 只追加 `outline_candidates.json`（不覆盖当前 HEAD） |
| `branch_service.py` | **R26 剧情走向候选服务（2026-11-18）**：生成 = 校验卡点枚举 → 组装「未回收伏笔 / 章末承诺 / 本章及后一章大纲」→ LLM 出 3~5 个方向 → 严格 JSON 解析（剥围栏，不做正则截取）→ **`branches_billing_enabled` 开启时按候选合计字数写 `settle.json kind=branch`（默认关闭）** → 落 `inline_drafts.json`（`kind=branch`，多批共存）；采纳 = 自然键 `(gen_id,item_id)` 幂等写入 `continue_drafts.json` v2，**不改正文、不落版本、不二次计费**；`client_token` 幂等复用 `inline_drafts.tokens` |
| `branch_prompt.py` | **R26 走向候选上下文与提示词（纯函数为主）**：伏笔 Top-5（`build_foreshadow` 同口径）、承诺台账（`pending_commitments` 最近 3 章）、本章+后一章大纲节点；Memory 上下文独立 6000 字预算；`parse_directions` 校验 `source_tag` 枚举与方向去重 |
| `generation_flow.py` | **R27 分步确认式生成流（2026-11-18，唯一状态源 `projects/<id>/generation_stage.json`）**：阶段 `research/outline/world/volume/chapters`；`get_flow` 只读 + run 侧写/digest 对账；`start_flow`/`confirm`/`set_mode`/`abort`；产物 digest=canonical JSON sha1（正文取分卷+章计划摘要，不读正文）；`confirm` 复用 `start_agent_run` 起 run（不新增生成通路），确认大纲/世界观时同步通过对应审阅门；幂等键 `(flow_id,stage,action,digest)` 落文件，项目级写锁串行化；`on_run_finished` 是生成主链路唯一新增钩子（无 flow 立即返回、异常只留日志），auto 模式在其后推进下一阶段。`task.json` 仍只表示当前 run，不承担编排状态。卡片渲染在 `generation_flow_cards.py`、共享阶段定义在 `generation_flow_defs.py` |
| `search_service.py` | **只读全文检索（R25 交付，R28/R29 共用）**：逐章 `iter_chapter_texts()` 流式扫描，正文/设定双 scope，前后 40 字片段，2000 万字或 3 秒上限（`truncated`），只读零计费；`search_enabled` 开关 |
| `writing_context.py` | **R29 写作侧栏只读聚合（2026-11-18）**：`build_writing_context(store, ch)` 一次返回当前章计划（`ChapterPlan.to_dict()`，字段名 `character_moves`）、按章计划文本名称命中的出场人物（≤12）、本章相关伏笔（`due_soon/overdue` 或 `reveal_ch==ch`）与五态计数；伏笔状态复用 `consistency_report.build_foreshadow`（ReaderLedger 唯一源），`reveal_in` 后端计算；`reader_ledger` 关闭、无大纲/世界观时降级空结构；零 LLM、零写盘、不计费 |
| `assistant/` | **小墨AI（REQ-小墨AI 一期）**：`prompt.py`（读取 `novel_gen/pipeline/agents/prompts/assistant.md`，mtime 缓存 + 降级）、`context.py`（只读项目产物组装 3 层结构 + 4 档裁剪：system 人设+Bible / chapter_context 事实块+正文 / dialogue+提问。**R28** `snapshot(span=)` 增段落渲染分支：`<paragraph_context>` = 段落原文 + 前后段窗口 + 命中 issue，正文预算按档位 1/3 折算 600–2400 字，不再注入整章；`build_prompt` 回传 `context_mode/budget_tier`）、`cards.py`（确定性卡片：质检扣分/问题清单/版本对比/正向实测，正向指标与阈值全部取自 `pipeline/ai_taste.py` 常量）、`service.py`（会话编排：输入三闸 → 锚点校验 → 组装 → LLM → 失败降级 → 输出合规 → 落库；R28 锚点随消息 `extra.anchor` 落库、响应带 `anchor_stale/context_mode/budget_tier`）、`inline_apply.py`（**R28 应用到正文**：message_id 回读校验 → 单段/跨段校验 → `settle.json kind=inline` 幂等结算 → 基座 `apply_inline_text(source=inline)`；写盘失败回滚账本与扣费） |
| `routers/` | 按域拆分路由（见 2.4） |
| `db/` | MySQL 数据层包：`base.py`（连接池/事务/表结构/init_schema+seed_defaults，含 style_roles.reference_text、skills 系列表 applicable_stages 与统一表 `skills` 幂等迁移、**小墨AI `conversations`/`messages` 建表**）、`users.py`（用户/返佣/认证/余额）、`projects.py`（项目归属/退款）、`skills.py`（技能/市场，统一读写 `skills` 表，platform/user/market 三源 + applicable_stages/version 透传）、`style_roles.py`（风格角色，reference_text 透传，挂载技能经 `skills` 表解析）、`teardowns.py`（拆书库）、`assistant.py`（小墨AI 会话/消息：会话 CRUD、消息追加与分页、最近 N 轮查询）、`traces.py`（agent_trace 全链路快照：MysqlTraceSink 落库 + 按 trace/project/user 查询 + P2-4 `_aggregate_quality`/`quality_report` 质量聚合报表）、**`config.py`（后台开关管理：FEATURE_FLAGS 注册表 → `sys_config` 表种子同步 + `sys_config_log` 审计 + 类型转换/列表/更新，SQL 唯一入口）**；`__init__.py` 统一 re-export，调用方 `from webapp import db` 不变 |
| `secret_encrypt.py` | BYOK Key 加密（Fernet，密文前缀 `enc:v1:`） |
| `pricing.py` | 定价档位（统一 3 元/万字，普通模式下线） |
| `referral.py` | 代理商业参数：`AGENT_DISCOUNT`(0.8) / `COMMISSION_RATE`(0.1) / `COMMISSION_BASE` / `REFERRAL_BONUS` |
| `mailer.py` | 邮件通知（验证码/退款通知站长） |
| `verify_code.py` | 邮箱验证码（6 位、10 分钟、60s 冷却、错 5 次作废） |
| `outline_parser.py` | 上传大纲文档解析（.txt/.md/.docx → 结构化字段） |
| `logger.py` | 统一日志（`logs/app.log`，5MB 轮转 ×3） |
| `admin_cli.py` | 站长命令行管理（users/balance/recharge/agent/...） |

### 2.4 webapp/routers/（按域拆分的路由模块）

| 模块 | 域 | 说明 |
|---|---|---|
| `system.py` | 系统 | health、定价、解析、邮件状态等 |
| `auth.py` | 账号 | 注册/登录/验证码/重置密码/绑定代理 |
| `me.py` | 我的 | 个人资料、余额、返佣、我的技能 |
| `skills.py` | Skills | 平台写作技能、技能市场 |
| `style_roles.py` | 风格角色 | 风格师增删改 + 技能挂载 + `reference_text` 范文透传（P2-1） |
| `projects_base.py` | 项目管理 | 列表/创建/详情/退费/归档/克隆/删除/下载（8）；建书快照 `style_role_reference` 进 config（P2-1） |
| `projects_outline.py` | 大纲 | 三级大纲/快照/差异（6）；`/outline/regenerate` 已删除，统一走 agent-runs `architect.outline` |
| `projects_chapters.py` | 章节 | 章节 CRUD/审校/扩写（10）；/review 返回 `final_review`（P2-2）；**REQ-双锚** `expand-selection` 注入风格范文+个人旧稿锚、`edit_chapter` 落 `user_edited` 人工修订标记；**R39** 增 `GET /chapters/{n}/versions/group/{group_id}`（候选组，开关 `chapter_multiversion` 关闭 404）与 `GET /style/fingerprint|drift`（开关 `style_fingerprint` 关闭 404）；版本列表/选择/删除允许「候选已生成但未顶稿（HEAD 为空）」的场景；`/chapters/{n}/rewrite`、`/regenerate-from/{n}`、`/chapters/batch` 已删除，统一走 agent-runs |
| `projects_world.py` | 世界观 | 人物卡/世界观/锁定/调研/伏笔/封面（10） |
| `projects_generation.py` | 生成控制 | **Agent 统一入口（唯一生成通道）**：`POST/GET /agent-runs`、`POST /agent-runs/{task_id}/stop`、`POST /agent-runs/estimate`（只读预估价，UX 评审 U2）、`GET/PUT /agent-prompts[/{agent}]`（人设不可变版本）、`/outline/candidates`、`/stop`（9）；业务全在 generate_service；旧生成接口（start/regenerate/rewrite/generate-outline/world-regenerate/volume-regenerate）已全部删除 |
| `projects_versions.py` | 产物版本 | **阶段1C**：outline/world 版本列表（含每版计费金额）/选择版本 select/select-impact 影响面/两版评审 `GET .../versions/review`（审校+评审两视角评论，零 LLM，评价口径在 `pipeline/version_review.py`）（4）；chapter 版本在 projects_chapters |
| `projects_consistency.py` | 全书体检 + 写作期告警 | **R2（2026-11-04）只读**：overview / coverage / foreshadow / conflicts / entities / mentions（6）；**R40（2026-12-07）新增 6 个**：`GET /consistency/alerts?ch=`、`GET /consistency/alerts/{aid}/evidence`、`POST /consistency/alerts/{aid}/ignore`、`POST /consistency/impact`、`GET /chapters/{no}/memory-preview`、`POST /chapters/{no}/rejected`；业务在 `novel_gen/pipeline/consistency_alerts.py`，`consistency_alert_panel` / `memory_preview` 关闭时各自 404，生成链路与既有体检不变 |
| `projects_archive.py` | 设定档案与素材库 | **R37（2026-12-07）**：档案分组浏览/检索/新增/编辑/删除/合并同义/导出（MD/JSON）/导入 + 素材导入（.txt/.md/.docx、≤2MB、路径穿越校验）与风险前置排查；列表用 `GET /api/projects/{id}/author-archive`（**不复用**既有 `POST .../archive` 项目归档）；开关 `author_archive` 关闭时全部 404；业务在 `webapp/archive_service.py`，只读投影在 `novel_gen/pipeline/archive_index.py` |
| `projects_staleness.py` | 章节上游过期标记 | **档1（2026-11-09）只读**：`GET /api/projects/{id}/chapters/staleness`；判定全在 `novel_gen/pipeline/chapter_staleness.py`（读时比对版本库 upstream，不落盘、零 LLM），须先于 chapters 注册；**档2（2026-11-09）** 同接口返回 `prev_rewrites` 与 `stale_causes=[prev_chapter]`（前文重写成因，与大纲/世界观成因分开） |
| `projects_inline.py` | **R25 内联写作 + 全文检索（2026-11-18）** | 生成 `POST /chapters/{no}/inline/generate`、采纳 `POST .../adopt`、草稿 `GET .../drafts`、预估 `GET .../estimate`（只读）；检索 `GET /api/projects/{id}/search`（R28/R29 共用，只读）。仅做鉴权/参数/异常→HTTP 映射，业务在 inline_service / search_service |
| `projects_branches.py` | **R26 剧情走向候选 + 写作便签（2026-11-18）** | 生成 `POST /chapters/{no}/branches/generate`、采纳为便签 `POST .../adopt`、便签列表 `GET .../notes`、删除单条 `DELETE .../notes/{draft_id}`；只做鉴权/参数/异常→HTTP，业务在 `branch_service` |
| `projects_writing.py` | **R29 写作侧栏只读聚合（2026-11-18）** | `GET /api/projects/{id}/writing-context?ch=N`：当前章计划/出场人物/本章伏笔/五态计数；只做鉴权、项目权限与 `ch` 校验（非法 400 `BAD_CHAPTER`），业务在 `webapp/writing_context.py`，不写盘、不计费 |
| `topics.py` | **R35 选题方案与价值验证（2026-12-07）** | 建书前选题：`POST /api/topics/propose`（一句想法→3~5 张方案卡，不计费/日限频）、`POST /api/topics/{id}/expand`（单卡重生成）、`POST /api/topics/{id}/validate`（拆书库溯源可行性）、`POST /api/topics/{id}/create-project`（复用 `POST /api/projects` 原子落地，重复提交只建一个）、`GET /api/topics`；开关 `topic_solution` 关闭时本文件全部 404，建书链路逐字不变；业务在 `core_topic.py` |
| `projects_polish.py` | **R36 分层润色与选句批注核销（2026-12-07）** | `POST /chapters/{no}/polish`、`GET /polish/{session_id}`、`POST /polish/{sid}/items/{iid}/accept|reject`、`POST /polish/{sid}/apply`、`POST /chapters/{no}/rules-check|compress|expand`、`GET /chapters/{no}/ai-report`、`GET /polish/ledger`；只做鉴权/参数/异常→HTTP，业务在 `polish_service`；`/polish/ledger` 先于 `{session_id}` 注册 |
| `outline_lint.py` | **R38 文体适配大纲与节奏可视化（2026-12-07）** | `GET /outline/templates`、`GET /outline/pacing?from_ch&to_ch`、`POST /outline/lint`、`POST /outline/lint/{iid}/ignore|apply`；模板/节奏受 `outline_genre_templates` 门控、校验受 `outline_lint` 门控，关闭一律 404；只做鉴权/门控/HTTP 映射，业务在 `outline_lint_service` |
| `assets.py` | **R41 创作资产包（2026-12-08）** | `GET /api/assets`、`POST /distill`、`POST /import`、`GET/PUT/DELETE /{ap_id}`、`POST /{ap_id}/apply`、`GET /{ap_id}/export`；全局开关 `asset_pack`（sys_config）关闭时全部 404，状态路由 `/import` `/distill` 先于 `/{ap_id}` 注册；归属越权一律 403；只做鉴权/参数/HTTP 映射，业务在 `webapp/asset_service.py`，文件校验在 `novel_gen/assets/pack.py` |
| `projects_export.py` | **R42 发布导出增强与复盘（2026-12-08）** | `GET/POST /api/projects/{id}/export/presets`、`POST .../export/check`、`POST .../export`（返回 zip 流）、`POST/GET .../reading-stats`；`_open` 统一 `_check_project_access` + 项目定位；`export_preset` 关闭时预设/检查/打包 404，`export_review` 关闭时复盘导入/读取 404；导出只读、不计费；业务在 `webapp/export_service.py` |
| `webapp/routers/privacy.py` | **R43 隐私脱敏与来源合规（2026-12-08）** | `GET/PUT /api/projects/{id}/privacy`、`POST /api/privacy/redact-preview`（本地预览不落盘）、`GET /api/privacy/terms?project_id=`（带版本号）、`GET /api/projects/{id}/sources`、`PUT .../materials/{mid}/source`；`prompt_redaction`/`source_registry` 关闭对应接口 404，两者皆关 terms 404；业务在 `webapp/privacy_service.py` |
| `admin.py` | 站长后台 | 用户/代理/项目/退款/流水/日志/系统参数 + `GET /api/admin/quality-report` 质量报表（P2-4）+ **`GET/PUT /api/admin/config` 生成引擎开关管理（100 开关，key 白名单+类型/范围/select 枚举校验+审计）** |
| `assistant.py` | 小墨AI | 项目内写作对话（REQ-小墨AI 一期）：会话创建/列表/详情（含消息分页）/发消息/删除 5 条；全部走 `_require_user` + `_check_project_access` + 会话归属校验；发消息同步返回回复与确定性卡片 |

> **R34 批次 0 路由占位**：`projects_export.py`（R42）已由 R42 落位正式路由；`assets.py`（R41）、`topics.py`（R35）、`projects_polish.py`（R36）、`projects_archive.py`（R37）、`outline_lint.py`（R38）均已落位。后续功能会话各自只改对应文件，避免反复修改 `server.py`。

> 拆分史：原 `webapp/server.py` 2853 行单文件 → `core.py` + `routers/`（2026-09-20，拆后 openapi 路由集合 96=96 逐字节一致）。**新增业务路由时按域放入对应 routers 模块，禁止回写 core.py/server.py 堆逻辑**。**2026-10-28 再拆 core.py 1377 行** → 薄门面 core.py + 6 业务域子模块（core_runtime/models/auth/project/settle/generate），行为零变化验证：全量 pytest 1053 绿 + /api 路由 127=127 逐字节一致 + 门面 161 符号再导出面完整。

### 2.5 前端 webapp/frontend/src/（Vue 3 + Element Plus + Vite）

| 目录 | 职责 |
|---|---|
| `api/` | 请求封装：`request.js`（axios + token 注入）、`auth/novel/project/admin/tools/assistant/inline/branches/writing/polish/archive` 按域分文件（`inline.js`：R25 生成/采纳/草稿/预估/检索 + `normalizeText`/`contentHash`/`newClientToken`；`branches.js`：R26 走向生成/采纳便签/便签读取删除；`writing.js`：R29 `writing-context` 只读聚合；`polish.js`：R36 三档润色/接受退回/应用/规则检查/压缩扩写/AI 报告/台账；`archive.js`：R37 设定档案/素材导入导出/合并；`assets.js`：R41 资产列表/沉淀/应用/导入导出；`export.js`：R42 预设/检查/发布包 blob/阅读数据导入读取；`privacy.js`：R43 项目隐私档位/预览/声明/来源清单） |
| `router/index.js` | 路由表（登录/书案/详情/**写作页 `project/:id/write`**/后台） |
| `stores/` | Pinia：`auth.js`（登录态）、`project.js`（当前项目） |
| `views/` | 页面：`Login` `ProjectList`（书案） `ProjectDetail`（沉浸阅读+编辑器；**新增「小墨AI」tab**） **`WritePage`（R25 独立写作页：左章节目录 / 中 textarea 正文内核 / 右「AI 写作 / 走向 / 检索」三 tab；R29 在编辑器与右侧面板之间挂只读参考侧栏）** `Admin`（9 板块后台，含 P2-4 质量报表 tab：得分分布/问题类型/弃书风险/阶段成本；**REQ-后台开关管理「系统设置」tab：按 memory/writing/review/guard/assistant 分组渲染 100 个生成引擎开关（switch/input-number/select/input），保存即全局生效**；**R37 新增「设定档案」tab（入口随 `author_archive` 开关显隐）**） |
| `components/` | `RechargeDialog` 充值、`LlmSettingsDialog` BYOK、`tools/ToolsPanel` 工具面板（风格角色管理 + P2-1 参考文风字段 + P2-2 全书终审块 + 旧三分支续写入口）、`outline/OutlineEditor` 三级大纲、`world/CharacterGraph` 人物关系、`assistant/AssistantPanel`（小墨AI 会话列表+消息区+模式/章节切换+定位跳章）、`assistant/AssistantCard`（确定性卡片渲染）、**`write/ChapterRail` `WritingEditor` `InlineFloatBar` `CandidatePanel` `StorySearch`（R25 基座组件契约，后续 R26/R28/R29 挂载复用）**、**`write/DirectionPanel`（R26 走向候选：卡点/方向数/走向卡/按此写/存便签/便签墙）**、**`write/WritingSidebar` + `write/sidebar/*`（R29 只读参考侧栏：本章/大纲/人物/伏笔/设定/搜索六页签，收起窄条、拖宽、localStorage 记忆、<1200px 覆盖抽屉、临期/逾期角标）**、**`write/PolishDrawer`（R36 建议抽屉：三档选择/逐条接受退回/越界标红/规则检查/AI 痕迹报告/应用写 1 版）**、**`write/AnnotationPopover`（R36 选句批注浮层：写一句意见只改选中区间）**、`layouts/MainLayout`、**`archive/ArchivePanel`（R37 设定档案 tab：分组浏览/检索/维护/合并同义/素材导入/风险提示/导出）**、**`asset/AssetPanel`（R41 创作资产 tab：从本书沉淀四类资产/跨书应用/引用提示/改名删除/`.mzpack` 导入导出；入口随全局 `asset_pack` 开关显隐，不新增一级导航）**、**`export/ExportPanel`（R42 发布导出与复盘 tab：版式预设切换/导出前检查与忽略留原因/四格式发布包下载/CSV 与手动录入阅读数据/留存曲线与流失定位；入口随 `features.export_preset`/`export_review` 显隐）**、**`PrivacySettingsDialog`（R43 项目内隐私入口：档位/白名单/词表/本地脱敏预览/声明与来源摘要；`ProjectDetail` 仅挂一行入口，随 `features.prompt_redaction`/`source_registry` 显隐；`LlmSettingsDialog` 设置区挂声明入口）** |
| `style.css` | 全局样式（深夜书房 × AI 工坊视觉语言） |

## 3. 核心类与接口（改代码先看这里）

### 3.1 novel_gen
- `NovelPipeline`（`pipeline/manager.py`）：整条流水线的唯一编排入口；webapp 通过 `core._open_pipeline(store)` 创建。
- `ProjectStore`（`store/project.py`）：单项目门面——读/写产物文件、状态机推进、进度统计；**产物文件（JSON）是项目状态唯一权威来源**。
- Agent 基类（`pipeline/agents/base.py`）：所有角色继承，统一实现"人设 + 挂载技能 → System Prompt"注入。
- `llm/factory.py`：按 provider 字符串创建客户端；`core._resolve_llm` 决定用平台 Key 还是用户 BYOK Key。

### 3.2 webapp（core.py 关键函数）
> 2026-10-28 拆分后这些函数分布在 6 个业务域子模块，经 `webapp.core` 门面统一再导出，调用面（routers / generate_service / server / 测试）不变。
- 鉴权链：`_require_user`（Header token）→ `_require_admin` → `_check_project_access`（项目归属/管理员全可见）〔core_auth〕。
- 结算链：`_compute_settle`（统一口径：增量/整批）→ `_settle_incremental`（**先落盘结算基线再扣费**）→ `_grant_consume_commission`（返佣）〔core_settle〕。
- 生成控制：`_acquire_slot`（全局信号量 3 并发）→ `_run_generation`/`_run_outline_only`/`_run_batch`（后台线程）→ `_mark_task`/`_clear_task`（task.json）〔core_generate + core_runtime〕。
- 任务持久化：`_resume_interrupted_tasks`（lifespan 启动时重拾中断任务）〔core_runtime〕。

### 3.3 数据库（MySQL，库 `mozao`）
| 表 | 用途 |
|---|---|
| `users` | 用户/余额/身份(is_admin)/折扣/邀请码 |
| `sessions` | 登录会话 token |
| `project_owner` | 项目归属（项目 ID ↔ 用户） |
| `recharges` | 充值流水 |
| `commission_log` | 代理返佣明细 |
| `refund_requests` | 退款申请与处理 |
| `skills` | **统一技能表（REQ-技能统一 阶段二）**：source∈{platform,user,market} + owner_id 区分权限/信任；platform=管理员可信、user/market=用户可写（拼 system 前清洗）；含 role/applicable_stages/version/downloads/market_id；旧 `writing_skills`/`user_skills`/`skill_market` 保留不 DROP（迁移回退） |
| `style_roles` / `style_role_skills` | 风格角色（人设 + P2-1 参考文风 `reference_text`）+ 挂载技能 |
| `sys_config` / `sys_config_log` | **后台开关管理（REQ-后台开关管理）**：全局生成引擎开关唯一运行时权威（106 项由 FEATURE_FLAGS seed 幂等同步，新增开关自动入表）；`sys_config_log` 记录每次修改的旧值/新值/operator |
| `agent_trace` | Agent 全链路执行快照（LLM 调用明细/成本事件/质量校验；trace_id 串联单次任务，预留 user_id/scene/extra 支撑监控与用户分析）；P2-4 `quality_report` 据此聚合质检分布/重写率/弃书风险；小墨AI 调用以 `scene=assistant` 落表 |
| `conversations` / `messages` | **小墨AI 会话（REQ-小墨AI 一期）**：`conversations`（project_id/user_id/title/mode/时间）与 `messages`（conversation_id/role/content/extra JSON：卡片、token、章节号、降级标记）；项目产物仍是评估事实来源，会话表只存对话 |
| `topic_proposals` | **R35 选题草案（R35 已落地）**：建书前的方案卡生命周期（id `tp_` 前缀/user_id/seed_text/genre/audience/cards JSON/status/project_id）；选题发生时项目目录尚不存在，故入库；`status` draft→used 原子更新 + `project_id` 回指保证重复提交只建一个项目 |
| `asset_packs` | **R41 资产包元信息（2026-12-08 落地）**：id `ap_` 前缀/user_id/name/asset_type/source_project_id/source_range/payload_path/schema_version；资产文件落 `DATA_DIR/assets/{user_id}/{ap_id}/asset.json`（线上 DATA_DIR=/data 持久卷，不新增卷）；资产是快照，与源书解耦；首期四类 style/world/foreshadow/terms |
| `export_presets` | **R42 用户自定义导出预设（R34 批次 0 预置）**：id/user_id/project_id/name/rules_json/时间；内置预设仍在 `novel_gen/export/export_presets.json` |

## 4. 关键数据流

**创建项目**：前端表单（含费用预估）→ `POST /api/projects`（core 校验计费封顶）→ 落 `project_owner` + 创建 `projects/<id>/` 目录（config.json 快照，**不含 API Key**）。

**生成**：`POST /api/projects/{id}/generate` → 鉴权/访问检查 → `_acquire_slot` → 落 `task.json` → 后台线程 `_run_generation`：`NovelPipeline` 逐阶段推进（调研→大纲→编辑质检→人物→逐章），每章完成写 `chapters/<n>.json` → 完成后结算 `_settle_incremental`（增量先落基线再扣费 + 返佣）→ `_clear_task`。

**断点续传**：任何阶段中断，重启后 `_resume_interrupted_tasks` 扫描残留 `task.json` → 重新打开 pipeline → 逐阶段检查产物文件存在性 → 只补缺失部分（幂等）。

**导出**：`projects/<id>/output/` 生成 TXT/EPUB/DOCX + 封面 PNG（限 5 次），同时拷到全局 `output/`。**R42**：导出记录 `projects/<id>/exports.json`（`{at,formats,preset,check_summary,book_version}`，保留最近 20 条）、阅读数据 `projects/<id>/reading_stats.json`（CSV 导入/手动录入规范化行），均原子写；发布包 zip 在内存组装、不入库。**R43**：项目隐私档位与词表唯一存 `projects/<id>/privacy.json`（原子写，运行期注入 `LLMConfig` 不落盘）；档位变更写 `ledger_audit.jsonl`（不含正文）；素材来源字段随 R37 `materials/{mid}.json` 扩展，不新增状态文件。

**小墨AI 对话**：前端 `POST /api/projects/{id}/assistant/conversations/{cid}/messages`（携带 `Idempotency-Key`）→ 鉴权/归属校验 → 输入三闸（空/超长/注入）→ 余额闸门（platform 模式余额≤0 调模型前 402）→ 先落 user 消息（带 `request_id`）→ 只读项目产物组装上下文（`review.json`/`chapter_design.json`/`book_memory.json`/`chapters/<no>.json`/config）→ `create_llm`（BYOK 优先，`scene=assistant` 落 `agent_trace`）→ 输出合规校验 → 确定性卡片 → 落 assistant 消息 → 单事务结算（独立 `assistant_billing` 账本，`UNIQUE(project_id, request_id)` 幂等，不写 `settle.json`/`ai_words_total`，失败记 `pending` 待补扣）；LLM 失败/空回答/安全拦截不扣费，失败只落 user 并返回 200 降级提示。

## 5. 关键机制（为什么这么设计）

| 机制 | 设计 | 目的 |
|---|---|---|
| 产物文件 = 唯一权威 | 项目状态完全由 `projects/<id>/` 下 JSON 决定，DB 只存归属/订单 | 断点续传幂等、不重复扣 token |
| 先落结算基线再扣费 | `_settle_incremental` 先写结算基线后扣余额 | 消除"扣费后崩溃重启重复扣费"窗口（宁可漏扣不重扣） |
| 任务持久化 | 线程启动落 `task.json`，lifespan 重拾 | 服务重启不丢生成任务 |
| `meta.json` 轻量缓存 | 项目列表页统计走 meta 缓存，章节未变化零文件读取 | 列表页性能 |
| BYOK 加密落库 | Fernet，密文前缀 `enc:v1:`；`.llm_encrypt.key` 不入库 | DB 泄露不暴露用户自配 Key |
| 登录限流 | `_LOGIN_MAX=8` / 5 分钟窗口 | 防爆破 |
| 全链路 trace（模块1） | LLM 层模板方法自动埋点（Prompt/返回/Token/耗时/错误栈）→ MySQL `agent_trace`；trace_id 串联单次任务；pipeline 阶段级 `agent_step` 语义记录 | 问题回溯、阶段2 监控/成本报表数据底座；sink 失败自动降级不阻塞 |
| 成本防护（模块2） | LLM 调用计数 + 累计 Token 阈值，超限抛 `AgentGuardError`；生成线程捕获后保留产物 + 超限提示（可断点继续）；事件写 trace | 防死循环/成本爆炸；mock 不挂 guard；`agent_guard.*` 可开关 |
| 输入/输出防护（模块3） | API 输入注入检测（命中 400）+ 拼 system 前清洗（custom_prompt/skill/用户技能）+ 输出基础合规校验 | 防 Prompt 注入篡改系统约束；正常创作输入零误报 |
| 结果自校验（模块4） | 每章保存前 QualityChecker（字数/重复/合规确定性规则 + 读者视角 LLM）→ 1 次自动重写 → 仍不通过标记 review.json + trace；**2026-10-28 词表换LLM 批次二**：机制面板结算事件锚点判定可 LLM 语义化（`llm_semantic_panel_anchor` 默认开，判两处面板数字间是否真实结算，失败回退锚点正则，issue 保持小改） | 减少人工返工；异常降级不阻塞 |
| 全局并发信号量 | `_GEN_SEMAPHORE = Semaphore(3)` | 防过载 |
| 全局开关覆盖（后台管理） | `FEATURE_FLAGS` 注册表 = 默认值唯一事实来源；启动初始化 `seed_defaults` 幂等同步进 `sys_config`（新增开关自动入表）；`_open_pipeline` 内 `_apply_global_overrides` 以表为准内存态覆盖 cfg（顶层/agent_guard/scene_limits），**config.json 项目快照不迁移不改写**；DB 异常降级走快照/默认并留痕 | 运行时开关收敛到管理后台、以表中数据为准；新增开关历史项目零迁移统一生效（用户核心动机） |
| 小墨段落协同（R28） | 问答按 `mode=inline_span` + `anchor{ch,start,end,text_sha}` 走段落渲染分支（3 层结构不变、4 档裁剪按 1/3 折算），锚点落 `messages.extra.anchor`；`text_sha`/越界只标 `stale` 不阻断；应用建议走「回读校验 → 单段校验 → `settle.json kind=inline` → `apply_inline_text(source=inline)`」，与 R25 采纳共用写通道，纯问答仍走 `assistant_billing` | 两笔账各自独立、不互相抵扣；避免把整章正文塞进每轮问答；保证「看到的就是能落盘的」与幂等不双扣 |

## 6. 部署架构

- 服务器：阿里云实例 `i-bp14oxtecrth3wbq6thc`，目录 `/opt/novel-gen`，`docker compose`（`mysql-mozao` + `novel-gen` 两个容器）。
- 前端多阶段构建：Dockerfile 第一阶段 `node:20-alpine` 内 `npm ci && npm run build`，第二阶段拷 dist 进 Python 镜像（`python:3.13-slim`，内置 Noto CJK 字体、Asia/Shanghai）。**本地无需 build、dist 不入库**。
- 数据卷：`projects`（中间产物）/ `output`（成品）/ `logs` / `data`（MySQL 数据，`NOVEL_DB_PATH=/data/novel_web.db` 由环境变量控制，容器实际走 mysql-mozao 服务）。
- 反代：nginx（服务器 `/etc/nginx/conf.d/mozao.conf`，反代 `127.0.0.1:8000`，HTTP 80 跳 HTTPS 301；域名 https://mozao.click，证书 Let's Encrypt 经 certbot 自动续期）。
- 发版：`git archive master` → workbench upload → 解压 → `docker compose up -d --build`。详见 `docs/rules/deploy.md`。

## 7. 改代码前的指引（防迷路）

1. **新业务路由** → `webapp/routers/<对应域>.py`，数据操作走 `webapp/db/` 对应域子模块已有函数，或在该域子模块内新增（禁止回写 base.py 堆 SQL）。
2. **改生成逻辑/提示词** → `novel_gen/pipeline/`（角色行为改 `agents/prompts/*.md`，编排改 `manager.py`）。
3. **改计费/返佣** → `webapp/pricing.py`、`webapp/referral.py`、`webapp/core_settle.py`（经 core.py 门面再导出）结算链。
4. **改前端页面** → `webapp/frontend/src/views|components/`，接口封装在 `src/api/`。
5. 不确定某文件干什么 → 先查 `docs/filemap.md`；涉及历史决策 → 查 `docs/decisions.md`。

## 8. 超长篇生成攻坚（第一批 + 第二批 + 二期已合入 devtest）

> 需求来源：`docs/REQ-超长篇生成攻坚.md`。治长文四大天花板：记忆稀释 / 文风漂移 / 大纲承诺衰减 / 成本线性爆炸。开关默认值以 `novel_gen/config.py` 为准，双锚默认全关（避免放大 AI 特征）。

### 8.1 新增模块

| 文件 | 职责 |
|---|---|
| `pipeline/pending_commitments.py` | 章末承诺台账：`build_commitment_ledger`（committed/missed/planted/must_carry_to_next 四类清单）、`compensation_block`（L1 上章补偿块）、`l2_hangover_block`（S3.3 L2 连续漏兑现→下章挂账镜头，章型豁免） |

### 8.2 关键落点

- **beat 门禁扩展（S3.2）**：`pipeline/beat_gate.py` —— loose 去标点匹配 `_norm_for_loose`/`_slot_hit(loose)`、章型白名单 `detect_chapter_type`（对话=引号占比≥0.35、过渡=<50字）、节点优先级 P0/P1/P2（`beat_node_priority`）；**2026-10-28 词表换LLM 批次一**：新增 `_llm_beat_coverage` 整章一次 LLM 语义覆盖判定（covered/hit/miss，开关 `llm_semantic_beat_gate` 默认开），失败回退 `_ACTION_SYNONYMS` 近义词表逐拍（原确定性路径保留兜底）。
- **承诺台账接线（S3.1）**：`store/project.py` 增 `pending_commitments_path/load/save/prev`；`stages.py` write() 落盘 + `_pending_compensation_block`（L1+L2 合并）注入 memory_context 前段（S1.3 前置）。
- **双锚（S2.1）**：`stages.py` `_teardown_anchor`/`_personal_anchor`，开关默认关返回空串，不注入。
- **降本（S4.3/S4.1）**：`llm/base.py`+`providers.py` `json_mode`→`response_format={"type":"json_object"}` + `prompt_cache_hit_tokens` 埋点；`templates.py:1644 chapter_prompt` 在 `prefix_cache_aligned` 下把稳定块（字数·硬指标+constraints+题材参考）前置 user 最前；`config.state_extract_frequency` 3→5。
- **伏笔原文存档（S1.1）**：`store/schemas.py ForeshadowItem.original_excerpt`；`pipeline/reader_ledger.py` `_archive_foreshadow_excerpts`（埋设章落盘时抽原文句）、`_foreshadow_block` 附【到期伏笔原文】。
- **周期再锚定（S2.2）**：`stages.py` `ChapterWriter._rolling_style_anchor(chapter_no)`（`chapter_no%style_reanchor_every==0` 时读 `BookMemory.good_block(top_n=3, max_chars=900)` 注入 system 前段）。
- **漂移检测（S2.4-L1）**：`pipeline/ai_taste.py` `style_drift_metrics`（句长均值/cv/TTR/填充词占比/明喻密度）+ `drift_score`，纯确定性每章可跑，供与前期章基线对比（**2026-10-28 词表换LLM 批次二**：AI 痕迹四维度已 LLM 化，漂移量化与统计阈值保持确定性）。
- **伏笔 stalled + 语义双路（S1.4）**：`reader_ledger.py` 状态机新增 `stalled`（planted 且埋后超 `ledger_stall_after` 章无推进、不在回收窗口 → 注入"冷却"提醒，防长文伏笔弃笔）；模块级 `semantic_foreshadow_check`（字面未命中时 LLM 判语义推进，默认关省成本）。
- **固定锚双轨（S2.3）**：`stages.py` `_fixed_style_anchor`（开头 1-2 章原文 + 个人旧稿作风格原点，永不替换，默认关防放大 AI 特征）；整章/场景两路径滚动锚+固定锚双轨合并注入。
- **L3 风格裁判（S2.5）**：`manager.py` `_run_verify`（每 verify_every 章）末尾接 `_style_judge_l3`——LLM 比对最近章 vs 风格原点输出六维差异，漂移维度≥阈值写 verify_issues（触发再锚定信号）。
- **远期大纲粗粒度（S3.6）**：`beat_gate.py` `compute_beat_coverage/assess_chapter` 增 `far_beats` 参数，远期节点不计 fail 分母（全远期 verdict=skip_far）；`stages.py` `_far_outline_beats` 从 key_nodes 取距当前>窗口节点，`outline_rolling_detail` 默认关。
- **fail 章二级复核（S3.4）**：`stages.py` `_beat_fail_judge`（仅 beat_gate=fail 且开关开时 1 次 pointwise judge，anti-length、judge 异模型族，确认未兑现才进 L3）；模块级 `_parse_json_obj` 健壮 JSON 解析（REQ 11.7）。默认关（启用待人工标注集验证>80%）。
- **R39 正文可控生成与多版并行（2026-12-08）**：`agent-runs` body 增 `generation_params={function,tone,pov,target_chars,versions(2|3),emphasis[]}`，`guard_generation_params` 在开关 `chapter_multiversion` 关闭时整段忽略（旧行为逐字不变）；`_generate_multiversion` 顺序生成 2–3 版候选，全部 `save_chapter(promote=False, group_id=...)` 复用既有 `chapter_versions.json`（**不建第二版本文件/表**），候选不顶稿、不跑章后账本；全部完成后一次 `settle_chapter_versions` 按各版实际字数计费，失败版回滚且不计费，选定后走既有 `sync_after_rewrite`。提示词注入仅当开关开启且参数非空（`stages._generation_params_block` 追加到 memory_context），`target_chars` 通过临时覆盖本次 run 独占的 `cfg.chapter_words` 生效。文风指纹/漂移在 `pipeline/style_fingerprint.py`（确定性零 LLM，原子写 `style_fingerprint.json`；章后增量更新、`GET /style/drift` 读时算）。

### 8.3 开关清单

- 第一批：`beat_loose_match`/`beat_chapter_type`/`beat_node_priority`/`pending_commitments` = True；`teardown_style_anchor`/`personal_style_anchor` = False（双锚默认关）。
- 第二批：`json_schema_output`/`prefix_cache_aligned`/`foreshadow_original_text`/`style_anchor_rolling`/`style_drift_check` = True；`style_reanchor_every` = 5（0=关）；`state_extract_frequency` 历史值 5（原 3）；**2026-11-16 定稿改 1=每章**（账本每章前进，代价每章 1 次小抽取）。
- 二期：`ledger_stalled`/`style_judge_l3` = True（默认开）；`ledger_stall_after` = 8；`style_judge_drift_threshold` = 2；`foreshadow_semantic_check`/`fixed_style_anchor`/`outline_rolling_detail`/`beat_fail_judge` = False（默认关，启用条件见 §8.4）。

### 8.4 二期项（已开发，部分默认关）

二期全部开发并合 devtest：S1.4（语义双路回收判定，stalled 默认开、语义核对默认关）/ S2.3（固定锚双轨，默认关）/ S2.5（L3 裁判，默认开）/ S3.6（远期大纲，默认关）/ S3.4（fail 章 judge，默认关——启用待自建 20-50 章人工标注集验证一致率>80%）；滚动细化大纲生成（S3.6 近窗分批细化）为后续项；S4.2（小模型静态路由）/ S4.4（润色分层）待各自 A/B 验证后另开。
