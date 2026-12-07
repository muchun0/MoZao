# -*- coding: utf-8 -*-
"""
配置层：加载 config.yaml，支持环境变量覆盖 API Key。

设计要点
- 所有可调参数集中在 YAML 配置，不改代码即可调参
- API Key 不写死在代码里：支持配置文件 / 环境变量两级读取
- 章节数由「目标总字数 / 单章字数」自动换算，向上取整
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# 内置题材列表（题材可选：允许自定义，不在此列表内也放行）
GENRES = ["玄幻", "仙侠", "都市", "科幻", "历史", "悬疑", "言情", "游戏", "奇幻", "体育", "军事", "自定义"]


def _env_int(name: str, default: int) -> int:
    """读取正整数环境变量；非法/缺失回默认值（配置项不因环境脏值崩溃）。"""
    try:
        value = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# R35 选题方案：单人每日 propose 次数上限（配置项而非功能开关；0/非法回默认）。
# 选题不产生正文，按「创建不扣费」处理，仅做频率限制防刷。
TOPIC_DAILY_LIMIT = _env_int("MOZAO_TOPIC_DAILY_LIMIT", 20)


# =====================================================================
# 功能开关注册表（唯一事实来源）
# ---------------------------------------------------------------------
# 所有功能开关/可调参数的默认值集中在这里，按功能模块分组。
# 新增开关：1) 在 FEATURE_FLAGS 注册一行；2) NovelConfig 加同名字段（默认值引用
# feature_default(key)）。save_config / load_config 会自动遍历注册表落盘与读取，
# 无需再手改 store 两处持久化逻辑。
# 模块约定：memory=记忆 / writing=正文生成 / review=审校质检 / guard=成本防护
#（guard 子项由 AgentGuardConfig 承载，落盘在 config.json 的 agent_guard 段，不进顶层）
# =====================================================================


@dataclass(frozen=True)
class FeatureFlag:
    module: str          # 功能模块：memory / writing / review / guard
    key: str             # NovelConfig 字段名
    default: object      # 默认值
    desc: str            # 说明


FEATURE_FLAGS: list[FeatureFlag] = [
    # ---- memory：记忆与长文一致性 ----
    FeatureFlag("memory", "memory_window", 5, "生成当前章时回填最近 N 章摘要，控制上下文成本"),
    FeatureFlag("memory", "memory_direct_read_chapters", 1, "前文直读：直读最近 N 章正文（0=关闭，保持纯摘要；P0-1）"),
    FeatureFlag("memory", "memory_direct_read_chars", 1200, "每章直读正文最大字符数（取章节尾部；P0-1；REQ-token优化 P0-5：2000→1200 降输入）"),
    FeatureFlag("memory", "character_state_tracking", True, "每章正文落盘后更新人物动态状态快照（P0-2）"),
    FeatureFlag("memory", "character_state_llm", True, "是否用 LLM 抽取状态细节（False=仅确定性出场记录，零 LLM 成本）"),
    FeatureFlag("memory", "chapter_state_tracking", True, "章间机制/世界状态账本：每章落盘后抽取章末状态（数字/生死/物品/时间），供下一章承接，防数字断链与死而复生（REQ-章内自洽与机制账本）"),
    FeatureFlag("memory", "chapter_state_llm", True, "是否用 LLM 抽取章末/场景状态（False=仅确定性面板数字正则，零 LLM 成本）"),
    FeatureFlag("memory", "lorebook_trim", True, "按章触发注入（Lorebook 式）：预测出场人物，只注入相关角色卡/伏笔，锁定项永不裁剪（P1-3）"),
    FeatureFlag("memory", "scene_state_mode", "auto", "场景间状态抽取模式（REQ-token优化 P0-1）：auto=高质量模式 LLM/普通模式确定性正则；llm=全部 LLM；deterministic=全部确定性正则（零 LLM）"),
    FeatureFlag("memory", "state_extract_frequency", 1, "章末/人物状态 LLM 抽取频率（REQ-token优化 P0-4；2026-11-16 定稿 1=每章）：每 N 章抽 1 次 LLM，其余章走确定性；1=每章（账本每章前进，代价每章 1 次小抽取）"),
    FeatureFlag("memory", "setting_cards", True, "分章设定卡索引（REQ-token优化 P1-1）：world 后确定性构建 setting_cards.json，按章只注入相关设定子集，构建失败回退全量注入"),
    FeatureFlag("memory", "scene_delta_inject", True, "场景 prompt 分层注入（REQ-token优化 P1-2）：首场景注入全量记忆，后续场景只注入增量块（已推进状态+人物卡子集+场景大纲），降重复输入"),
    FeatureFlag("memory", "reveal_tracking", True, "揭示执行跟踪：每章检测 world_reveals 真相关键词是否按计划在正文兑现（提前剧透/到点未揭示），落 reveal_status.json，全书完成汇总报告；无关键词旧数据跳过检测"),
    FeatureFlag("memory", "book_memory", True, "小说级记忆系统（P0-7）：质检出问题→踩坑账本→重写/场景 prompt 注入本作历史错误+修复指令，同模式≥2次升级永久纪律，针对本书持续进化；False=关闭（管线行为与 P0-5 一致）"),
    FeatureFlag("memory", "book_memory_top_n", 5, "踩坑账本注入 Top-N 条数（P0-7）：按出现次数×最近频率排序取前 N 条注入重写/场景 prompt"),
    FeatureFlag("memory", "pitfall_inject_min_count", 2,
                "踩坑账本注入最小出现次数（REQ-踩坑账本注入对账）：只注入 count>=N 的踩坑，与 "
                "escalate() 的 count>=2 同口径，防单次低频问题过度束缚正常生成"),
    FeatureFlag("memory", "pitfall_reconcile", True,
                "踩坑账本注入对账开关（REQ-踩坑账本注入对账）：各注入点落盘 expected vs actual "
                "明细；False=只注入不对账（注入行为完全不变）"),
    FeatureFlag("memory", "pitfall_reconcile_fail_fast", False,
                "注入对账 Fail Fast（REQ-踩坑账本注入对账）：True=连续 L3 达阈值时抛错中断生成；"
                "默认 False——本项目按生成字数收费，不用只读观测函数的判定掐断用户已付费的生成"),
    FeatureFlag("memory", "pitfall_reconcile_streak", 3,
                "注入对账 L3 连续章数阈值（REQ-踩坑账本注入对账）：连续 N 章 L3 才升级告警；0=关闭该判定"),
    FeatureFlag("memory", "pitfall_reconcile_book_limit", 5,
                "注入对账 L3 单书累计章数阈值（REQ-踩坑账本注入对账）：单书累计 N 章 L3 升级告警；0=关闭该判定"),
    FeatureFlag("memory", "user_memory", True, "用户级记忆库（跨书创作偏好继承）：从用户全部作品蒸馏偏好/跨书纪律/文风锚，新书创建与生成时自动继承注入；False=关闭（不蒸馏不记录）"),
    FeatureFlag("memory", "user_memory_inject_top", 5, "用户级跨书纪律注入 Top-N 条数：按次数×跨书数排序取前 N 条注入正文 prompt"),
    FeatureFlag("memory", "reader_ledger", True, "读者认知账本+伏笔承诺状态机+爽点配额（REQ-reader-ledger）：写章时注入读者已知/在等/误认、临期/超时伏笔收束提醒、爽点节奏缺口提示；False=全部关闭（不读不写不注入）"),
    FeatureFlag("memory", "ledger_stalled", True, "伏笔 stalled 状态（超长篇攻坚 S1.4）：埋后超 N 章仍无推进（未到回收窗口）标记 stalled 并注入提醒，防长文伏笔冷却；False=不标不提醒"),
    FeatureFlag("memory", "ledger_stall_after", 8, "伏笔 stalled 判定阈值（超长篇攻坚 S1.4）：埋后超 N 章无推进即标记 stalled；0=关闭"),
    FeatureFlag("memory", "foreshadow_semantic_check", False, "伏笔语义双路回收判定（超长篇攻坚 S1.4）：字面命中之外的语义推进低频 LLM 核对（默认关，省成本；开启后按 state_extract_frequency 降频）；True=开启"),
    FeatureFlag("memory", "foreshadow_lead", 3, "伏笔临期窗口：距 reveal_ch 提前 N 章开始注入'本章应开始收束该伏笔'（REQ-reader-ledger）"),
    FeatureFlag("memory", "foreshadow_original_text", True, "伏笔原文片段存档（超长篇攻坚 S1.1）：埋设章落盘时确定性抽 1-3 句关键句存 original_excerpt（≤150 token/条），due_soon/overdue 章随收束提醒注入原文块；False=不抽不注入（向后兼容）"),
    FeatureFlag("memory", "chapter_commit", True, "章节原子提交+投影一致性（REQ-借鉴webnovel A/B）：每章收尾把章后入账（人物状态/章末机制/揭示执行/读者账本）收敛为一次统一提交——先落基线、失败留痕、同章幂等，并写 projection_log 供一致性体检；False=回退原分散调用（行为不变）"),
    FeatureFlag("memory", "book_facts", False, "单一只读状态视图（REQ-R20 / TECH-R20，M0）：把既有账本聚合成 book_facts.json，写章/大纲/世界观按预算注入同一份事实；只读、不接管写入；False=完全回退改造前行为（逐字等价，回滚依据）"),
    FeatureFlag("memory", "event_stream", False, "事件流 append-only（REQ-R21 / TECH-R21，M1）：events.jsonl 追加写 + consumption.json 消费水位侧车；False=事件仍读 book_memory（M0 行为）"),
    FeatureFlag("memory", "foreshadow_unified", False, "伏笔唯一写入源（REQ-R21 M1）：foreshadowing.json 为唯一写入口，回收必须带 evidence，世界观点与设定卡降级为派生视图；False=沿用三处各自更新（M0 行为）"),
    FeatureFlag("memory", "conflict_guard", False, "确定性冲突前置（REQ-R21 M1）：五类规则写前判定，命中时在补偿块之后、硬区之前注入「冲突提醒」；False=不注入（M0 行为）"),
    FeatureFlag("memory", "timeline_view", False, "时间线只读视图（REQ-R21 M1）：/book-facts 的事件/线索/时间线/冲突查询接口；False=查询接口 404（M0 行为）"),
    FeatureFlag("memory", "state_graph", False, "状态图谱只读服务（REQ-R22 M2）：/book-facts/graph 一次返回「版本+来源+四视图（世界事实/角色认知/发展线/可能分支）」，生成链路与外部消费者共用同一契约；False=接口 404，消费方走 M1 分散查询（完全回退）"),
    FeatureFlag("memory", "state_graph_v2", False, "每书 Canon 事实图（REQ-R24 G0'）：节点+带证据的边、八类体检、子图检索、时点视图与 impact（/book-facts/canon-graph）；派生层只读、不落盘、无证据不建边；True 时 death_state/item_owner 两条冲突规则改读图；False=接口 404，行为完全回退 R22 四视图"),
    FeatureFlag("memory", "plan_graph", False, "每书 Plan 计划图（REQ-R24 P0/P1）：由大纲确定性编译分章约束（`plan_graph.json`），写前按 Base+Plan+Canon 派生 `<chapter_constraints>` 块并与冲突提醒合并去重（合计 ≤300 字符、must 每章 ≤5 条，超出降 should）；False=完全不渲染，行为逐字回退"),
    FeatureFlag("memory", "ledger_proposal", False, "账本提案审批（REQ-R30 M1）：模型写章时新增的人物/物品先落 proposals/ 提案，未合并绝不进 world/注入上下文；True=生成提案并开放合并/驳回接口；False=不产生提案，world 仍由生成链路直写"),
    # ---- writing：正文生成质量 ----
    FeatureFlag("writing", "style_reanchor_every", 5, "周期轻量再锚定（超长篇攻坚 S2.2）：每 N 章把本作高分片段(book_memory goods)作为滚动风格锚注入 system 前段，治文风/语感漂移；0=关闭"),
    FeatureFlag("writing", "style_anchor_rolling", True, "滚动风格锚（超长篇攻坚 S2.2）：用 book_memory goods 最近高分片段做滚动风格源（每章每次生成都可用，周期性注入由 style_reanchor_every 控制）；False=关闭"),
    FeatureFlag("writing", "fixed_style_anchor", False, "固定风格锚（超长篇攻坚 S2.3）：开头1-2章原文+个人旧稿作风格原点、永不替换，与滚动锚双轨；默认False（双锚体系默认关防放大AI特征）；True=开启"),
    FeatureFlag("writing", "style_drift_check", True, "L1 确定性漂移检测（超长篇攻坚 S2.4）：每章量化句长波动系数/口头禅/词汇多样性 TTR/比喻密度，输出漂移分供与前期章基线对比，治几十万字后文风漂移；False=关闭"),
    FeatureFlag("writing", "style_drift_threshold", 60, "文风漂移 L1 检测阈值（超长篇攻坚 S2.4）：漂移分低于此值报'文风漂移-L1'小改提示并轻扣 5 分；0=关闭单章提示（检测仍跑）"),
    FeatureFlag("writing", "fanqie_style", True, "番茄节奏：黄金三章 + 爽点闭环 + 断章 + 移动端排版"),
    FeatureFlag("writing", "pacing_density", "medium", "爽点密度：low(慢热)/medium(适中)/high(密集)"),
    FeatureFlag("writing", "plot_speed", "medium", "剧情推进速度：slow(细腻)/medium(适中)/fast(快节奏)"),
    FeatureFlag("writing", "action_plan_first", False, "正文前独立生成人物行动表（REQ-token优化 P0-2：默认并入拆场景输出，不再独立调用；True=恢复独立调用）"),
    FeatureFlag("writing", "scene_split", True, "场景级生成：单章目标≥2000 字自动拆场景逐段写（普通模式也可用；P1-2）"),
    FeatureFlag("writing", "scene_plan_align", True, "拆场景规划对齐大纲人物动线（REQ-scene-plan-align）：事件清单从大纲 character_moves 逐拍切分确定性派生，LLM 只做场景切分与细节补充；moves 缺失/派生失败自动回退原 LLM 规划路径"),
    FeatureFlag("writing", "chapter_design", True, "章级设计卡（REQ-chapter-design 一期）：从大纲章级 conflict/emotion + 世界观 conflict_matrix 确定性派生逐章设计卡（冲突核心与升级阶梯/情绪落点/出场角色关系/对白功能），写章前幂等生成并注入正文 prompt 作正向创作指引；False=不生成不注入"),
    FeatureFlag("writing", "polish_hq_only", True, "整章润色仅高质量模式启用（REQ-token优化 P0-3：普通模式跳过润色，省整章输入+输出；False=普通模式也润色）"),
    FeatureFlag("writing", "teardown_style_anchor", False, "拆书库题材文风锚（REQ-双锚风格锚定）：写手阶段注入同题材爆款文风与手法（弱约束，只借鉴语感严禁抄袭）；2026-10-14 朱雀归因实测为独立负面变量（无锚18.25% vs 有锚55.01% AI特征），决策默认关闭"),
    FeatureFlag("writing", "personal_style_anchor", False, "个人旧稿文风锚（REQ-双锚风格锚定 + 超长篇攻坚 S2.1）：有 user_edited 人工修订章节时抽取其风格注入（弱约束）；默认关闭（个人锚无条件注入会引入作者风格但可能放大模板化表达，需显式开启）"),
    FeatureFlag("writing", "payoff_quota", True, "爽点配额（REQ-reader-ledger）：按题材 A/B 校验章级节奏（爽文 3 章小爽/10 章大爽/15 章里程碑），近窗口未达成则注入写章提示（软约束不阻断）"),
    FeatureFlag("writing", "auto_rewrite_rounds", 0, "章节质检未通过时自动整章重写的最大轮数（0=不自动重写：一次操作只产1个版本、只扣1份钱；重写已收费，需要自动多稿时调高）"),
    FeatureFlag("writing", "task_state_machine", False, "任务状态机与快照（REQ-R30 M0）：每次 Agent run 建 runs/<task_id>/state.json + snapshot.json，task.json 降级为进度投影；False=完全回退（不建状态/快照，task.json 行为逐字不变）"),
    FeatureFlag("writing", "supervisor_mode", "off",
                "固化 Supervisor 编排（REQ-R32 / R30-M2）：off=旧流程逐字不变；shadow=只计算与记录不生效；on=生效。"
                "on 需同时满足 task_state_machine=true、handover_v1=true、agent_guard.quality_check=true、"
                "auto_rewrite_rounds=0，否则启动即 400"),
    FeatureFlag("writing", "supervisor_max_steps", 0,
                "Supervisor 任务级步数上限（REQ-R32）：0=按章节数动态 max(200, 10+5×章节数)，硬上限 5000；"
                "正数=显式硬上限；超限停止并转人工"),
    FeatureFlag("writing", "supervisor_daily_run_limit", 30,
                "Supervisor 外部客户端每日派发上限（REQ-R32 Q5）：内部派发不计入，外部 HTTP 入口维持 30/日；0=不限"),
    FeatureFlag("review", "supervisor_repair_rounds", 1,
                "Supervisor 每章自动修复上限（REQ-R32）：0=不自动修；超限发 repair_exhausted 转人工"),
    FeatureFlag("review", "supervisor_max_repairs", 3,
                "Supervisor 单任务累计修复上限（REQ-R32，跨章累计）：与 AgentGuard 项目级预算取交集"),
    FeatureFlag("review", "supervisor_shadow_log", True,
                "shadow 期写 shadow_decisions.jsonl（REQ-R32）：上限 1000 行；False=不写影子决策日志"),
    # ---- review：审校质检 ----
    FeatureFlag("review", "ai_taste_check", True, "AI 痕迹量化检测：成文后按确定性规则给分，低于阈值扣分产出 issue（P1-4）"),
    FeatureFlag("review", "ai_taste_threshold", 60, "AI 痕迹分阈值（0-100），低于则触发扣分（P1-4）"),
    FeatureFlag("review", "final_review", False, "全书终审：整本书写完后的终审编辑（高质量模式默认开启；P2-2）"),
    FeatureFlag("review", "stage_gate", True, "多Agent阶段门禁：每阶段产出后准出校验，不合格自动重生成（REQ 多Agent协作分层优化）"),
    FeatureFlag("review", "stage_gate_retries", 2, "阶段门禁最大自动重生成轮次，超限由总控仲裁放行（REQ 多Agent协作分层优化）"),
    FeatureFlag("review", "consistency_llm_check", False, "章内前后矛盾 LLM 自检（REQ-token优化 P1-3）：默认仅高质量模式开启；普通模式按 consistency_llm_every 降频兜底"),
    FeatureFlag("review", "consistency_llm_every", 3, "章内矛盾 LLM 自检降频（REQ-章内自洽与机制账本·扩展）：普通模式每 N 章抽 1 次（1=每章；高质量模式不受此限）"),
    FeatureFlag("review", "rule_consistency_check", True, "规则条款一致性 LLM 校验（REQ-通用机制类型适配）：含规则集（rule_set）的书每章对照当前生效规则检查矛盾/私增/跨副本串场；False=关闭返回空问题；失败降级不阻塞"),
    FeatureFlag("review", "rule_consistency_every", 1, "规则一致性校验降频（REQ-通用机制类型适配）：普通模式每 N 章检查 1 次（1=每章；高质量模式不受此限）"),
    FeatureFlag("review", "handover_v1", False, "人机交接工单（REQ-R30 M1）：硬红线/低置信/预算/人工暂停在编排层生成工单，blocking 工单让任务停在 pending_review；False=不产生工单、不暂停，完全回退"),
    FeatureFlag("review", "handover_sample_rate", 20, "低置信抽检比例（REQ-R30 M1）：mid 级问题按 task_id+章号稳定哈希抽 N% 进人工审阅，未抽中自动放行但全量留痕；0=不抽检（全部自动放行）"),
    FeatureFlag("review", "handover_low_confidence_count", 3, "低置信判定阈值（REQ-R30 M1）：单章中改/小改问题数 ≥N 判 low_confidence（默认 3）；0=关闭该判定"),
    FeatureFlag("review", "targeted_rewrite", True, "定点重写（REQ-token优化 P1-4）：质检触发重写时只重写问题段落窗口，不整章重出；无定位点退回复核回整章"),
    FeatureFlag("review", "verify_combined", True, "一致性校验合并（REQ-token优化 P1-5）：每 N 章一次调用输出一致性/读者/编辑三类结果，替代 3 连调用"),
    FeatureFlag("review", "verify_every", 5, "一致性校验触发频率（REQ-token优化 P1-5）：每 N 章一次（原每 3 章）"),
    FeatureFlag("review", "style_judge_l3", True, "L3 风格裁判（超长篇攻坚 S2.5）：每 verify_every 章用 LLM 比对最近章 vs 风格原点(开头锚)，输出六维差异；漂移维度≥style_judge_drift_threshold 触发滚动锚刷新；False=关闭(省成本,仅L1确定性漂移)"),
    FeatureFlag("review", "style_judge_drift_threshold", 2, "L3 风格裁判触发阈值（超长篇攻坚 S2.5）：漂移维度数≥N 即判定需再锚定并触发滚动锚刷新"),
    FeatureFlag("review", "outline_rolling_detail", False, "远期大纲粗粒度（超长篇攻坚 S3.6）：beat_gate 分母只算窗口内节点，距当前>outline_far_skip 的远期节点不计入 fail 判定（方向约束）；默认False；True=开启(滚动细化大纲生成为后续项)"),
    FeatureFlag("review", "outline_far_skip", 30, "远期大纲窗口阈值（超长篇攻坚 S3.6）：距当前章>N 的节点视为远期，beat_gate 判定时排除"),
    FeatureFlag("review", "beat_fail_judge", False, "fail 章 LLM 二级复核（超长篇攻坚 S3.4）：仅对 beat_gate=fail 章跑 1 次 pointwise judge 确认未兑现清单（anti-length、judge 异模型族），防误报；返回未兑现清单才进 L3 定点重写；默认 False（启用待自建 20-50 章人工标注集验证一致率>80%）"),
    FeatureFlag("review", "editor_diff_revise", True, "编辑质检修正改 diff 式（REQ-token优化 P1-6）：只输出需改字段，Python 合并回大纲，不重吐全大纲 JSON"),
    FeatureFlag("review", "outline_multi_candidate", True, "P1-3-B 编辑质检多版本候选：审稿未通过时生成 2-3 个不同侧重(结构/人物/钩子)的修订候选存 store，由用户挑选(Sudowrite 式)，而非自动采用单一 diff；False=保持自动修正"),
    # ---- 三期：Beat 覆盖度门禁 / 场景体检 / 思维链可视化（产品化）----
    FeatureFlag("review", "beat_gate", True, "Beat 覆盖度门禁（三期 F1）：正文生成后自检对章计划（大纲 core_event/character_moves）拍序列的覆盖率，分级记录到 beat_gate.json（检测+提示，不独立重生成）"),
    FeatureFlag("review", "beat_gate_min_coverage", 0.6, "Beat 覆盖度通过阈值（三期 F1）：覆盖率≥此值=pass"),
    FeatureFlag("review", "beat_gate_warn_coverage", 0.4, "Beat 覆盖度警告阈值（三期 F1）：覆盖率<此值=fail，[warn,min)=warn"),
    FeatureFlag("review", "beat_loose_match", True, "Beat loose 匹配（REQ-超长篇生成攻坚 S3.2）：覆盖判定时先做去标点/空白归一再匹配，缓解近义改写/标点差异导致的假阴性"),
    FeatureFlag("review", "beat_chapter_type", True, "Beat 章型白名单（REQ-超长篇生成攻坚 S3.2）：正文确定性判定章型（对话/情绪/过渡），对话/情绪章自动降阈值或 skip，治'对话章 0% 被误判 fail'的误伤"),
    FeatureFlag("review", "beat_node_priority", True, "Beat 节点分级（REQ-超长篇生成攻坚 S3.2）：大纲节点 P0/P1/P2 分级，覆盖率分母只算 P0+P1（P2 氛围节点不计入，防'非关键节点拉低覆盖'误伤）；未提供分级数据时默认全 P1 向后兼容"),
    FeatureFlag("review", "pending_commitments", True, "章末承诺台账（REQ-超长篇生成攻坚 S3.1）：beat_gate 后确定性生成四类清单（已兑现/漏兑现/新埋/下章必补）落 pending_commitments.json，下章 chapter_design 注入补偿块；False=不读不写不注入"),
    FeatureFlag("review", "scene_inspector", True, "场景体检开关（三期 F2）：对已生成章节做字数/事件推进/重演/承接/钩子确定性体检并给修复建议"),
    FeatureFlag("review", "chain_of_thought", True, "思维链可视化开关（三期 F4）：聚合计划-产出-校验三段产物为只读视图"),
    FeatureFlag("writing", "branch_continue", True, "三分支续写选择开关（三期 F3）：一次生成 3 个方向（冲突升级/埋伏笔/转折）续写候选，用户选一条再写"),
    FeatureFlag("writing", "planned_events", True, "作者计划事件（REQ-R22 L3）：时间线可新增/拖拽「计划事件」落章并写 planned_events.json；写对应章时注入计划事件约束块，False=不读不注入（只读视图仍可展示已有计划卡）"),
    # ---- guard：成本防护（AgentGuardConfig 承载，环境变量可覆盖）----
    FeatureFlag("guard", "enabled", True, "AgentGuard 总开关"),
    FeatureFlag("guard", "stale_gate", True, "生成前章节一致性门禁（档3）：目标章之前存在 stale 章且不在本次范围内时 409 提示（可确认继续）；unknown 只提示不拦截；关闭后守卫直接放行"),
    FeatureFlag("guard", "max_loops", 200, "单任务最大 LLM 调用次数"),
    FeatureFlag("guard", "max_tokens", 2_000_000, "单任务累计 Token 上限"),
    FeatureFlag("guard", "input_check", True, "输入注入检测"),
    FeatureFlag("guard", "output_check", True, "输出基础合规校验"),
    FeatureFlag("guard", "quality_check", True, "章级 ReaderAgent 结果自校验（agent_guard.quality_check）"),
    FeatureFlag("guard", "json_schema_output", True, "JSON 输出约束（超长篇攻坚 S4.3）：chat_json 时 provider 支持则传 response_format json_object，消除解析重试；provider 不支持自动降级 parse_tip 路径"),
    FeatureFlag("guard", "prefix_cache_aligned", True, "前缀缓存对齐（超长篇攻坚 S4.1）：提示词稳定前缀（system+固定设定+风格锚）前置、变化内容置后，使跨调用前缀逐字节一致以命中 DeepSeek 前缀缓存价；并埋 cache_hit 验证命中率"),
    # ---- 门禁质检正向影响（REQ-门禁质检正向影响）：负向检查→正向闭环 ----
    FeatureFlag("review", "compliance_clean_rewrite", True, "P0-1 合规红线删旧稿重写：合规命中（basic_content_check 9 条硬词表）时强制整章重写、prompt 不携带【当前正文】、best 择优跳过合规稿、无健康旧版时不落盘；False=回落现有定点重写/落盘行为"),
    FeatureFlag("review", "compliance_education", True, "P0-2 合规首次教育：本书内某 rule_category 首次命中时，重写 prompt 注入「该内容违反平台合规要求+如何正面改写」教育块（重复命中只重写不重复教育）；False=仅删旧稿重写不教育"),
    FeatureFlag("review", "diag_feedback", True, "P0-3 质检诊断回喂：issue 补 fix_suggestion/expected_gain，重写 prompt 用带建议的 issue_block（reask 非盲重写）；False=回退旧 issue_block 格式（仅 type+detail）"),
    FeatureFlag("review", "good_pool_layer", True, "P0-4 good 账本分层入账：通过即入账（记录层无条件），注入层分示范池(demo)/候选池(cand)；hook>=4 或 score>=85 入 demo；False=回落原「score>=85 且无大改」门槛"),
    FeatureFlag("review", "good_src_isolation", True, "P0-4 good 来源隔离：外部/用户样例直接入 demo，本作自产片段只作风格锚且 demo 中限量；False=不区分来源"),
    FeatureFlag("review", "good_rotate", True, "P0-4 good 采样轮换：每类在近窗口内按 index 轮换选取 + 跨章相似度控制，防永远锁最近几章导致套路重复；False=回落原「每类取最新」"),
    FeatureFlag("review", "style_homogeneity_check", True, "P0-4 手法/句式层同质度度量：跨章某类手法/句式使用率持续上升时产出软提示 issue 并降该类注入权重（防古德哈特）；False=关闭同质度检测"),
    FeatureFlag("review", "hook_positive_anchor", True, "P0-5 追更欲正向锚：hook>=4 的章片段入 good 示范池 + hook_streak 账本累计；False=关闭正向锚与 streak"),
    FeatureFlag("review", "hook_streak_freeze", True, "P0-5 streak 容错：连续达标中断时允许 1 次 freeze（不重置）；False=断签即重置"),
    FeatureFlag("review", "reflexion_note", True, "P1-1 Reflexion 反思笔记：重写 >=2 轮仍未通过时，让 LLM 写一句「错在哪、下次怎么写对」存入 book_memory.reflections，后续章生成注入为先验；False=关闭反思入账（仅记录失败不留反思）"),
    FeatureFlag("review", "enhance_pass", False, "P1-2 StageGate 正向增强旁路：质检通过(无大改)但仍有 warn 级问题或追更欲未满时，可选触发一次 LLM 增强润色(钩子更强/爽点更密/伏笔呼应)，复检通过且分数不降才采纳，否则保留原稿；受 AgentGuard 成本账约束(与重写共用 revise 限额)；默认关控成本，开启才增强"),
    FeatureFlag("review", "suggestion_lib", True, "P1-3 EditorReviewer 建议指令库：编辑审稿建议按手法分类(对话/战斗/情绪/环境/叙事)沉淀进 book_memory.suggestion_lib，写章生成时注入复用；False=建议仅审稿时展示，不入库不注入"),
    FeatureFlag("review", "beat_positive_supply", True, "P1-4 BeatGate 正向供给：missing 拍不仅列「漏了」，同时给「该拍可往哪个方向写」的示范指引(零LLM规则模板)存入 beat_gate，下一章生成时注入兑现；False=beat_gate 仅负向报漏不供给方向"),
    FeatureFlag("review", "repetition_direction", True, "P2-1 RepetitionDetector 正向替换供给：重复类问题命中重写时，除「每事件只写一遍」禁令外，注入「新方向候选」（未兑现承诺/伏笔/场景多样化），让模型知道往哪走；False=重写仅禁重复不给新方向"),
    # ---- REQ-词表换LLM 批次一（2026-10-28）：4 处写死语义词表换 LLM 语义判断，词表保留确定性兜底 ----
    FeatureFlag("review", "llm_semantic_beats", True, "节拍序列 LLM 语义抽取（REQ-词表换LLM 批次一 beats.py）：正文按规范节拍标签（盘问/戳穿/失控/死亡/复活/对峙/包扎/装晕/离场/约定）LLM 抽取节拍序列供重演检测；LLM 失败/非结构化自动回退 _BEAT_DICT 词表；False=纯词表"),
    FeatureFlag("review", "llm_semantic_beat_gate", True, "Beat 门禁 LLM 语义覆盖判定（REQ-词表换LLM 批次一 beat_gate.py）：整章一次 LLM 判大纲各拍动作/限定语义是否在正文兑现（输出 covered/hit/miss），替代 _ACTION_SYNONYMS/_MOD_SYNONYMS 近义词表判定；LLM 失败回退词表；False=纯词表"),
    FeatureFlag("writing", "llm_semantic_scene_events", True, "场景事件 LLM 语义判定（REQ-词表换LLM 批次一 scene_event_utils.py）：事件归一动作/冲突对象/因果粘连合并/场景正文事件复写 4 处 LLM 判断，替代 _SCENE_ACTION_NORM/_SCENE_RESCUE_VERBS/_CAUSAL_BEAT_RE；LLM 失败回退词表；False=纯词表"),
    FeatureFlag("review", "llm_semantic_mechanism", True, "机制卡三要素 LLM 语义校验（REQ-词表换LLM 批次一 validator.py）：开书时 LLM 判机制卡是否覆盖机制语义/结算规则/代价终局（每本 1 次），替代 _MECH_SEMANTIC/_MECH_SETTLE/_MECH_END 信号词表；LLM 失败回退词表；False=纯词表"),
    FeatureFlag("review", "llm_semantic_ai_taste", True, "AI 痕迹四维度 LLM 语义判定（REQ-词表换LLM 批次二 ai_taste.py）：LLM 判连接词堆砌/情绪词直白宣告/填充词口头禅/直白点破句式（整章 1 次），替代 CONNECTIVE_WORDS/EMOTION_WORDS/_FILLER_WORDS/_DIRECT_PATTERN 词表命中判定；LLM 失败回退词表+统计；False=纯词表统计"),
    FeatureFlag("review", "llm_semantic_panel_anchor", True, "面板结算事件锚点 LLM 判定（REQ-词表换LLM 批次二 quality.py）：LLM 判两处面板数字之间（seg 段）是否发生真实结算事件（非回忆/转述/他人语境/快死未死），替代 _PANEL_EVENT_ANCHORS/_PANEL_EVENT_RECALL 锚点正则；LLM 失败回退词表；False=纯词表"),
    # ---- REQ-质检三层重构：L1 确定性闸门 / L2 多维评委 / L3 聚合 ----
    FeatureFlag("review", "reviewer_layered", True, "质检三层链路总开关（REQ-质检三层重构）：True=L1 确定性闸门→L2 多维评委→L3 聚合器；False=回退重构前旧编排路径（紧急回退）"),
    FeatureFlag("review", "plot_reviewer", False, "情节结构评委（L2 plot 维度）：大纲核心事件兑现/事件推进/场景同构/节奏松紧/断章张力；默认关（本期保守上线，开启后高质量每章、普通模式降频），False=该维度不可用、不发起调用"),
    FeatureFlag("review", "plot_reviewer_every", 3, "情节评委普通模式降频：每 N 章跑 1 次（1=每章；高质量模式不受此限）"),
    # ---- assistant：小墨AI 写作对话（REQ-小墨AI 一期，只读诊断，不改稿不扣费）----
    FeatureFlag("assistant", "assistant_enabled", True, "小墨AI 总开关：项目页写作对话（章节评估/改稿建议），关闭后前后端入口隐藏"),
    FeatureFlag("assistant", "assistant_max_tokens", 1500, "小墨AI 单次回复最大 token（硬顶，控成本）"),
    FeatureFlag("assistant", "assistant_context_token_limit", 20000, "小墨AI 单轮输入 token 估算上限，超出按固定顺序裁剪（不拒绝）"),
    FeatureFlag("assistant", "assistant_history_turns", 6, "小墨AI 上下文保留最近 N 轮对话（层3 对话窗口）"),
    FeatureFlag("assistant", "assistant_quota_enabled", False, "小墨AI 次数/限次计费开关（本期保持 False，仅预留接入点；按字数计费不使用此开关）"),
    FeatureFlag("assistant", "assistant_billing_enabled", True,
                "小墨AI 按字数计费总开关：True=平台 Key 对余额>0 用户开放并按回答字符数结算；"
                "False=退回仅 BYOK、不扣费（紧急回退）"),
    FeatureFlag("assistant", "assistant_require_user_key", False,
                "小墨AI 强制仅允许用户自带 Key（True 时优先于计费开关；默认 False 表示允许平台 Key）"),
    # ---- version：产物版本化（TECH-Agent用户化与版本化 阶段1A）----
    FeatureFlag("version", "versioned_product", True,
                "版本化门面总开关（阶段1A）：True=outline/world 建真实版本库、save_chapter 走 "
                "VersionedProduct 门面；False=紧急回退（save_chapter 走原实现、outline/world "
                "不建版本库、恢复 outline_snapshots 自动快照）"),
    FeatureFlag("version", "version_limit_chapter", 15,
                "每章版本上限（超出淘汰最旧，跳过 selected/HEAD）"),
    FeatureFlag("version", "version_limit_outline", 5,
                "大纲版本上限（单版可达数百 KB，5 版覆盖回滚需求）"),
    FeatureFlag("version", "version_limit_world", 5, "世界观版本上限（同大纲）"),
    FeatureFlag("version", "unified_generate", True,
                "Agent 统一触发入口全局紧急回退开关（TECH-Agent用户化与版本化 阶段1B，评审 I-12）："
                "True=开放 /api/projects/{id}/agent-runs；False=全站 503（sys_config 后台一键回退，"
                "不做单项目灰度）"),
    FeatureFlag("version", "agent_run_daily_limit", 30,
                "单项目每日 Agent run 启动上限（0=不限）：旧 REGEN_DAILY_LIMIT（每日 10 次免费重写）"
                "随 9 个旧接口删除后防滥用只剩并发守卫，此开关按日兜底防误触/脚本刷量导致的意外扣费"
                "（UX 评审 F2）"),
    # ---- R34 批次 0：R35–R43 新能力开关预注册（默认全关；关闭态与当前行为逐字一致）----
    # R35 选题方案与价值验证
    FeatureFlag("writing", "topic_solution", False,
                "选题方案卡（REQ-R35）：新建弹窗「说一句想法」→ 方案卡 → 可行性验证 → 落地建书；"
                "False=保持当前空表单，/api/topics/* 404"),
    # R36 分层润色与选句批注核销
    FeatureFlag("review", "polish_tiers", False,
                "分层润色与批注核销（REQ-R36）：L1/L2/L3 档位 + 选句批注 + 核销台账；"
                "False=整章润色保持一刀切，/polish/* 404"),
    FeatureFlag("review", "polish_rule_check", True,
                "润色规则层检查（REQ-R36）：仅在 polish_tiers 开启时生效；按 TECH-R36 默认 True"
                "（零成本确定性检查，被上层 polish_tiers 门控，关闭态行为逐字不变）"),
    # R37 设定档案开放与素材库
    FeatureFlag("memory", "author_archive", False,
                "设定档案与素材库（REQ-R37）：档案浏览/维护/检索 + 素材导入导出；"
                "False=设定页只读隐藏，/archive、/materials 404"),
    # R38 文体适配大纲与节奏可视化
    FeatureFlag("writing", "outline_genre_templates", False,
                "体裁大纲模板（REQ-R38）：模板选择器 + 分层大纲；False=仅小说三幕结构"),
    FeatureFlag("review", "outline_lint", False,
                "大纲结构校验（REQ-R38）：确定性规则 + 一次语义审读落 outline_lint.json；"
                "False=不生成、校验接口 404"),
    # R39 正文可控生成与多版并行
    FeatureFlag("writing", "chapter_multiversion", False,
                "正文多版并行（REQ-R39）：功能/基调/视角参数 + 2–3 版候选；"
                "False=versions 强制 1，走现有单版路径"),
    FeatureFlag("review", "style_fingerprint", False,
                "文风指纹与漂移（REQ-R39）：确定性计算风格指纹与漂移报告；False=不计算不展示"),
    # R40 一致性告警与可干预闭环
    FeatureFlag("memory", "consistency_alert_panel", False,
                "写作期一致性告警（REQ-R40）：/consistency/alerts 投影 + 误报标记 + 影响面；"
                "False=抽屉隐藏、新增接口 404"),
    FeatureFlag("memory", "memory_preview", False,
                "记忆装配预览（REQ-R40）：/chapters/{no}/memory-preview 只读预览；False=不提供预览"),
    # R41 创作资产包跨书复用
    FeatureFlag("memory", "asset_pack", False,
                "创作资产包（REQ-R41）：四类资产沉淀 + 跨书调用 + .mzpack 导入导出；"
                "False=资产页不可见、接口 404"),
    # R42 发布导出增强与复盘
    FeatureFlag("writing", "export_preset", False,
                "平台版式导出预设（REQ-R42）：预设应用 + 发布包打包；False=现有四种导出不变"),
    FeatureFlag("writing", "export_review", False,
                "导出复盘（REQ-R42）：阅读数据 CSV 导入与曲线；False=复盘入口隐藏、导入接口 404"),
    # R43 隐私脱敏与来源合规
    FeatureFlag("writing", "prompt_redaction", False,
                "提示词脱敏（REQ-R43）：LLM 唯一出口包装层按档位脱敏；"
                "False=factory 返回未包装实例，请求体与当前逐字符一致"),
    FeatureFlag("memory", "source_registry", False,
                "素材来源登记（REQ-R43）：materials 增来源字段与导出清单；False=素材不显示来源字段"),
]


def feature_default(key: str) -> object:
    """按 key 取开关默认值（NovelConfig 字段默认值引用，保证单一事实来源）。"""
    for f in FEATURE_FLAGS:
        if f.key == key:
            return f.default
    raise KeyError(f"FEATURE_FLAGS 中未注册开关: {key}（新增开关请先在 config.py 注册）")


def feature_modules() -> list[str]:
    """返回已注册的功能模块（保持注册顺序、去重）。"""
    seen: list[str] = []
    for f in FEATURE_FLAGS:
        if f.module not in seen:
            seen.append(f.module)
    return seen


def list_feature_flags(module: str | None = None) -> list[FeatureFlag]:
    """按模块筛选开关清单（module=None 返回全部）。"""
    return [f for f in FEATURE_FLAGS if module is None or f.module == module]


def _coerce_feature(raw, default):
    """把 config.json 里的原始值按默认值类型转换；缺失/None 用默认值。"""
    if raw is None:
        return default
    if isinstance(default, bool):
        return bool(raw)
    if isinstance(default, int):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return str(raw) or default
    return raw


# 各 Provider 的默认模型与默认 base_url（OpenAI 兼容协议）
# 权威源已迁至 novel_gen/llm/capabilities.py（能力档案）；此处保留同名常量
# 供历史引用过渡（core_project / teardown_lib / run_web 等），后续可逐步改引 capabilities。
from .llm.capabilities import (  # noqa: E402  (置于此处以避免顶部循环依赖)
    PROVIDER_PROFILES,
    list_providers,
    normalize_provider,
    provider_defaults,
    resolve_profile,
    thinking_extra,
)

PROVIDER_DEFAULTS: dict[str, dict] = provider_defaults()

# 调研阶段联网搜索源默认地址
SEARCH_PROVIDER_DEFAULTS: dict[str, dict] = {
    "bocha": {
        "api_url": "https://api.bochaai.com/v1/web-search",
        "env_key": "BOCHA_API_KEY",
        "header_key": "Authorization",
        "header_value": "Bearer {key}",
    },
    "serper": {
        "api_url": "https://google.serper.dev/search",
        "env_key": "SERPER_API_KEY",
        "header_key": "X-API-KEY",
        "header_value": "{key}",
    },
}


# 平台默认 provider 与默认模型（新项目/新配置的落点；换 provider 时见 _apply_provider_defaults）
# 2026-11-21 REQ-R31：平台消费从火山方舟（doubao / Ark 接入点）切到 DeepSeek。
DEFAULT_LLM_PROVIDER = "deepseek"
DEFAULT_LLM_MODEL = "deepseek-flash"


@dataclass
class LLMConfig:
    provider: str = DEFAULT_LLM_PROVIDER   # 默认走 DeepSeek；doubao / openai / zhipu / qwen / moonshot / custom / mock 可按需切换
    model: str = DEFAULT_LLM_MODEL         # 默认 deepseek-flash；留空则取能力档案默认模型（custom 必填）
    api_key: str = ""               # 留空则读环境变量（custom 无 env_key，需显式提供）
    base_url: str = ""              # 留空则取能力档案的默认地址（custom 必填）
    temperature: float = 0.8        # 生成随机度：大纲/人物偏低，正文偏高
    top_p: float = 0.0              # 0 表示不设置（由 API 默认）；防同质化建议 0.75-0.85
    max_tokens: int = 4096          # 单次响应上限（单章输出建议 >= 4000）
    # ---- 多 Provider 兼容（2026-11：配置全量透传，不再写死策略）----
    thinking: str = "off"           # 默认关闭思考（Ark 接入点背后为思考型模型，避免推理 token 挤占正文）；auto=按能力档案 / on / off
    extra_body: dict = field(default_factory=dict)   # 厂商私有参数透传（top_k/thinking 等）
    headers: dict = field(default_factory=dict)      # 自定义请求头（网关/代理鉴权用）
    timeout: float = 180.0          # 单次响应超时（质检场景可克隆为更短）
    max_retries: int = 3            # SDK 重试次数（0=不重试）
    # ---- R43 提示词脱敏（运行期注入，不落盘：隐私配置唯一存放在 projects/{id}/privacy.json）----
    redact_level: str = ""                          # off/contact/full；空=不包装（请求体逐字符一致）
    redact_whitelist: list = field(default_factory=list)  # 主角/虚构名白名单，参与脱敏豁免
    redact_terms: list = field(default_factory=list)      # 真实人名/机构名词表（full 档）


@dataclass
class SearchConfig:
    """调研阶段的联网搜索源配置。留空 provider 则只使用内置知识库 + LLM 先验知识。"""
    provider: str = ""      # "" / "bocha"(博查) / "serper"(Google via serper)
    api_key: str = ""
    api_url: str = ""       # 留空取该 provider 默认地址
    count: int = 5          # 每个 query 返回的搜索结果条数


@dataclass
class AgentGuardConfig:
    """Agent 生产级加固配置（阶段1）。

    - enabled=False 时本模块全部防护关闭（等同改造前行为），用于紧急降级。
    - input_check / output_check / quality_check 独立开关，可分别关闭。
    - max_loops / max_tokens 为单任务级兜底阈值；scene_limits 按业务场景细化。
    - 阈值可从环境变量覆盖：AGENT_GUARD_MAX_LOOPS / AGENT_GUARD_MAX_TOKENS / AGENT_GUARD_ENABLED 等。
    """

    enabled: bool = True            # 总开关
    max_loops: int = 200            # 单任务最大 LLM 调用次数（全局兜底，防死循环）
    max_tokens: int = 2_000_000     # 单任务累计 Token 消耗上限（防成本爆炸）
    input_check: bool = True        # 模块3：输入注入检测
    output_check: bool = True       # 模块3：输出基础合规校验
    quality_check: bool = True      # 模块4：ReaderAgent 结果自校验
    scene_limits: dict = field(default_factory=lambda: {
        "research": 30,    # 调研
        "outline": 40,     # 大纲（含分批）
        "world": 25,       # 人物/世界观
        "chapter": 150,    # 单章正文（含扩写/摘要兜底）——11章高质量模式每章约4-6次调用，留重试余量
        "revise": 30,      # 单章改稿/重写（高质量模式按章触发）
        "review": 25,      # 单章审校/校验（高质量模式按章触发）
    })


@dataclass
class NovelConfig:
    title: str = "未命名小说"
    genre: str = "玄幻"             # 题材，可自定义
    total_words: int = 100_000      # 单本目标总字数
    chapter_words: int = 3000       # 单章目标字数（对齐网文单章实际 3k 量级；旧默认 2500）
    style: str = ""                 # 文风要求（如「轻松诙谐」「冷峻写实」），留空由模型自由发挥
    premise: str = ""               # 核心创意/一句话简介，留空则仅按题材生成
    # ---- 用户自定义设定（扩展字段）----
    background: str = ""            # 故事背景/时代/世界观（强约束，必须严格遵循）
    hero: str = ""                  # 主角设定：姓名/身份/性格/目标（强约束）
    characters: list[str] = field(default_factory=list)  # 配角/反派预设（强约束，可留空让 AI 补）
    plot_direction: str = ""        # 剧情走向/关键情节/必须出现的桥段（参考方向，AI 可细化）
    forbidden: list[str] = field(default_factory=list)   # 避雷/不想出现的元素（强约束）
    # ---- 质量增强开关（编辑质检/去AI味/防同质化/人物立体化已固化全开，无后台开关；其余默认值见 FEATURE_FLAGS）----
    editor_review: bool = True                                    # 大纲生成后执行编辑视角质检，不通过则自动修正一次（固化开启）
    de_ai: bool = True                                            # 正文生成时注入去AI味写作约束（固化开启）
    style_reanchor_every: int = feature_default("style_reanchor_every")    # 周期轻量再锚定（S2.2）：每 N 章注入滚动风格锚；0=关
    style_anchor_rolling: bool = feature_default("style_anchor_rolling")    # 滚动风格锚（S2.2）：用 book_memory goods 高分片段作滚动风格源
    fixed_style_anchor: bool = feature_default("fixed_style_anchor")        # 固定风格锚（S2.3）：开头1-2章原文+个人旧稿作风格原点，默认关
    style_drift_check: bool = feature_default("style_drift_check")            # L1 漂移检测（S2.4）：每章量化句长波动/TTR/口头禅/比喻密度
    style_drift_threshold: int = feature_default("style_drift_threshold")      # L1 漂移检测阈值（S2.4）：漂移分低于此值报小改提示
    anti_similarity: bool = True                                  # 防同质化：常驻System提示词，拒绝套路/人物内在矛盾/有代价/只展示不叙述（固化开启）
    character_depth: bool = True                                  # 人物立体化：角色卡一致性 + 选择代价 + 生活体感细节 + 出场标签/对话辨识度（固化开启）
    fanqie_style: bool = feature_default("fanqie_style")         # 番茄节奏：黄金三章开篇纪律 + 爽点四环节 + 章末断章 + 移动端排版 + 轻量世界观/力量体系
    confirm: bool = False           # 历史字段（R27 起废弃，不参与编排；保留读写兼容旧配置）
    generation_mode: str = ""       # R27 分步确认：""=未设置 / auto / stepwise（项目级显式设置优先）
    # ---- memory：记忆与长文一致性（P0-1/P0-2，默认值见 FEATURE_FLAGS）----
    memory_window: int = feature_default("memory_window")        # 生成当前章时回填最近 N 章摘要，控制上下文成本
    stale_gate: bool = feature_default("stale_gate")             # 生成前章节一致性门禁（档3）：False=守卫直接放行
    memory_direct_read_chapters: int = feature_default("memory_direct_read_chapters")  # 前文直读：直读最近 N 章正文（0=关闭，保持纯摘要）
    memory_direct_read_chars: int = feature_default("memory_direct_read_chars")        # 每章直读正文最大字符数（取章节尾部）
    character_state_tracking: bool = feature_default("character_state_tracking")       # 每章正文落盘后更新人物动态状态快照
    character_state_llm: bool = feature_default("character_state_llm")                 # 是否用 LLM 抽取状态细节（False=仅确定性出场记录）
    chapter_state_tracking: bool = feature_default("chapter_state_tracking")           # 章间机制/世界状态账本：每章落盘后抽取章末状态供下一章承接
    chapter_state_llm: bool = feature_default("chapter_state_llm")                     # 是否用 LLM 抽取章末/场景状态（False=仅确定性面板数字正则）
    lorebook_trim: bool = feature_default("lorebook_trim")                             # 按章触发注入（Lorebook 式裁剪，P1-3）
    scene_state_mode: str = feature_default("scene_state_mode")                        # 场景间状态抽取模式：auto/llm/deterministic（REQ-token优化 P0-1）
    state_extract_frequency: int = feature_default("state_extract_frequency")          # 章末/人物状态 LLM 抽取频率：每 N 章 1 次（REQ-token优化 P0-4）
    setting_cards: bool = feature_default("setting_cards")                             # 分章设定卡索引（REQ-token优化 P1-1）
    scene_delta_inject: bool = feature_default("scene_delta_inject")                   # 场景 prompt 分层注入（REQ-token优化 P1-2）
    reveal_tracking: bool = feature_default("reveal_tracking")                         # 揭示执行跟踪（REQ-揭示执行跟踪）：每章检测真相锚定词兑现，落 reveal_status.json
    book_memory: bool = feature_default("book_memory")                                 # 小说级记忆系统（P0-7）：质检出问题→踩坑账本→注入本作历史错误
    book_memory_top_n: int = feature_default("book_memory_top_n")                      # 踩坑账本注入 Top-N 条数（P0-7）
    pitfall_inject_min_count: int = feature_default("pitfall_inject_min_count")        # 踩坑账本注入最小出现次数（≥N 才注入）
    pitfall_reconcile: bool = feature_default("pitfall_reconcile")                     # 踩坑账本注入对账开关（只读观测）
    pitfall_reconcile_fail_fast: bool = feature_default("pitfall_reconcile_fail_fast")  # 对账 Fail Fast（默认关，见 FEATURE_FLAGS）
    pitfall_reconcile_streak: int = feature_default("pitfall_reconcile_streak")         # 对账 L3 连续章数阈值
    pitfall_reconcile_book_limit: int = feature_default("pitfall_reconcile_book_limit")  # 对账 L3 单书累计章数阈值
    user_memory: bool = feature_default("user_memory")                                 # 用户级记忆库（跨书创作偏好继承）：新书创建与生成时继承注入
    user_memory_inject_top: int = feature_default("user_memory_inject_top")            # 用户级跨书纪律注入 Top-N 条数
    reader_ledger: bool = feature_default("reader_ledger")                             # 读者认知账本+伏笔承诺状态机+爽点配额（REQ-reader-ledger）
    ledger_stalled: bool = feature_default("ledger_stalled")                            # 伏笔 stalled 状态（S1.4）：超 N 章无推进标记并提醒
    ledger_stall_after: int = feature_default("ledger_stall_after")                     # 伏笔 stalled 判定阈值（S1.4）：埋后超 N 章无推进
    foreshadow_semantic_check: bool = feature_default("foreshadow_semantic_check")      # 伏笔语义双路回收判定（S1.4）：低频 LLM 语义核对（默认关）
    foreshadow_lead: int = feature_default("foreshadow_lead")                          # 伏笔临期窗口：距 reveal_ch 提前 N 章开始收束提醒
    foreshadow_original_text: bool = feature_default("foreshadow_original_text")        # 伏笔原文片段存档（S1.1）：埋设章抽原文句，回收章注入
    chapter_commit: bool = feature_default("chapter_commit")                           # 章节原子提交+投影一致性（REQ-借鉴webnovel）：每章收尾统一提交 + projection_log
    book_facts: bool = feature_default("book_facts")                                   # 单一只读状态视图（REQ-R20 M0）：账本聚合为 book_facts.json + 三视图预算注入；False=回退改造前
    event_stream: bool = feature_default("event_stream")                               # 事件流 append-only（REQ-R21 M1）：events.jsonl + consumption.json
    foreshadow_unified: bool = feature_default("foreshadow_unified")                   # 伏笔唯一写入源（REQ-R21 M1）：foreshadowing.json + 回收证据
    conflict_guard: bool = feature_default("conflict_guard")                           # 确定性冲突前置（REQ-R21 M1）：五规则写前提醒
    timeline_view: bool = feature_default("timeline_view")                             # 时间线只读接口（REQ-R21 M1）
    state_graph: bool = feature_default("state_graph")                                 # 状态图谱只读服务（REQ-R22 M2）
    state_graph_v2: bool = feature_default("state_graph_v2")                           # Canon 事实图 G0'（REQ-R24）
    plan_graph: bool = feature_default("plan_graph")                                   # Plan 计划图 + 约束注入（REQ-R24 P1）
    ledger_proposal: bool = feature_default("ledger_proposal")                         # 账本提案审批（REQ-R30 M1）：模型新增设定先落提案，未合并不生效
    # ---- 模式选择 ----
    mode: str = "auto"              # auto=现有工作流（调研→大纲→人物→逐章）；expand=AI扩写（用用户提供的大纲/简要内容直接扩写）
    expand_input: str = ""          # 扩写模式的输入：用户提供的大纲/简要内容（mode=expand 时必填）
    content_type: str = ""          # expand 模式下的输入类型：""=大纲/梗概（纯扩写）；"chapters"=已有分章正文（续写）；"chapters_expand"=扩写已有章节
    expand_targets: list = field(default_factory=list)  # 扩写范围：章节号列表，空=全部已有章节
    with_research: bool = False     # expand 模式可选项：生成前先做一次爆款共性调研（产出 research.json + 沉淀拆书库，并作为扩写参考）；auto 模式始终调研，此字段忽略
    llm: LLMConfig = field(default_factory=LLMConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    skill_prompt_append: str = ""     # 管理员配置的写作风格 skill 追加内容
    style_role_id: int = 0            # 写作风格角色（style_roles.id），0=不选
    style_role_prompt: str = ""       # 风格角色人设+挂载技能组装后的提示词（创建项目时快照）
    style_role_reference: str = ""    # P2-1 few-shot 文风锚定：风格角色携带的参考文风片段（创建项目时快照，注入正文）
    # ---- 节奏控制参数（默认值见 FEATURE_FLAGS）----
    pacing_density: str = feature_default("pacing_density")      # 爽点密度：low(慢热)/medium(适中)/high(密集)
    plot_speed: str = feature_default("plot_speed")              # 剧情推进速度：slow(细腻)/medium(适中)/fast(快节奏)
    action_plan_first: bool = feature_default("action_plan_first")  # 正文前独立生成人物行动表（REQ-token优化 P0-2：默认并入拆场景输出）
    scene_split: bool = feature_default("scene_split")              # 场景级生成下沉普通模式（单章≥2000字自动拆；P1-2）
    scene_plan_align: bool = feature_default("scene_plan_align")    # 拆场景规划对齐大纲人物动线（REQ-scene-plan-align）
    chapter_design: bool = feature_default("chapter_design")        # 章级设计卡（REQ-chapter-design 一期）：确定性派生逐章设计卡注入正文 prompt
    polish_hq_only: bool = feature_default("polish_hq_only")        # 整章润色仅高质量模式（REQ-token优化 P0-3）
    teardown_style_anchor: bool = feature_default("teardown_style_anchor")  # 拆书库题材文风锚：写手阶段注入同题材爆款文风与手法（REQ-双锚风格锚定）
    personal_style_anchor: bool = feature_default("personal_style_anchor")  # 个人旧稿文风锚：有 user_edited 章则抽取其风格注入（S2.1 默认关）
    payoff_quota: bool = feature_default("payoff_quota")                    # 爽点配额：按题材校验章级节奏，未达成注入写章提示（REQ-reader-ledger）
    auto_rewrite_rounds: int = feature_default("auto_rewrite_rounds")       # 章节质检未通过自动整章重写最大轮数（0=不自动重写，一次一版）
    task_state_machine: bool = feature_default("task_state_machine")         # 任务状态机与快照（REQ-R30 M0）：state.json 为唯一权威，task.json 仅投影
    ai_taste_check: bool = feature_default("ai_taste_check")        # AI 痕迹量化检测开关（P1-4）
    ai_taste_threshold: int = feature_default("ai_taste_threshold") # AI 痕迹分阈值（P1-4）
    final_review: bool = feature_default("final_review")             # 全书终审：整本书写完后的终审编辑（高质量模式默认开启；P2-2）
    stage_gate: bool = feature_default("stage_gate")                 # 多Agent阶段门禁：每阶段产出后准出校验（REQ 多Agent协作分层优化）
    stage_gate_retries: int = feature_default("stage_gate_retries")  # 阶段门禁最大自动重生成轮次（REQ 多Agent协作分层优化）
    consistency_llm_check: bool = feature_default("consistency_llm_check")  # 章内矛盾 LLM 自检：默认仅高质量模式（REQ-token优化 P1-3）
    consistency_llm_every: int = feature_default("consistency_llm_every")   # 章内矛盾 LLM 自检降频：普通模式每 N 章 1 次（REQ-章内自洽与机制账本·扩展）
    rule_consistency_check: bool = feature_default("rule_consistency_check")  # 规则条款一致性 LLM 校验（REQ-通用机制类型适配）：仅 rule_set 类型启用
    rule_consistency_every: int = feature_default("rule_consistency_every")   # 规则一致性降频：普通模式每 N 章 1 次（高质量模式不受此限）
    handover_v1: bool = feature_default("handover_v1")                       # 人机交接工单（REQ-R30 M1）：硬红线/低置信/预算/暂停 → 工单 + pending_review
    supervisor_mode: str = feature_default("supervisor_mode")                # 固化 Supervisor（REQ-R32）：off/shadow/on
    supervisor_repair_rounds: int = feature_default("supervisor_repair_rounds")  # 每章自动修复上限
    supervisor_max_steps: int = feature_default("supervisor_max_steps")      # 任务级步数上限（0=动态）
    supervisor_max_repairs: int = feature_default("supervisor_max_repairs")  # 单任务累计修复上限
    supervisor_daily_run_limit: int = feature_default("supervisor_daily_run_limit")  # 外部每日派发上限
    supervisor_shadow_log: bool = feature_default("supervisor_shadow_log")   # shadow 决策日志
    handover_sample_rate: int = feature_default("handover_sample_rate")      # 低置信抽检比例（%）：mid 按稳定哈希抽样进人工审阅
    handover_low_confidence_count: int = feature_default("handover_low_confidence_count")  # low_confidence 判定：单章中改/小改 ≥N
    targeted_rewrite: bool = feature_default("targeted_rewrite")     # 定点重写（REQ-token优化 P1-4）
    verify_combined: bool = feature_default("verify_combined")       # 一致性校验合并（REQ-token优化 P1-5）
    verify_every: int = feature_default("verify_every")              # 一致性校验频率：每 N 章一次（REQ-token优化 P1-5）
    style_judge_l3: bool = feature_default("style_judge_l3")         # L3 风格裁判（S2.5）：每 verify_every 章 LLM 比对风格，超阈值触发滚动锚刷新
    style_judge_drift_threshold: int = feature_default("style_judge_drift_threshold")  # L3 裁判触发阈值（S2.5）：漂移维度数阈值
    outline_rolling_detail: bool = feature_default("outline_rolling_detail")   # 远期大纲粗粒度（S3.6）：beat_gate 分母只算窗口内节点，默认关
    outline_far_skip: int = feature_default("outline_far_skip")                # 远期大纲窗口阈值（S3.6）：距当前章>N 视为远期排除
    beat_fail_judge: bool = feature_default("beat_fail_judge")                 # fail 章 LLM 二级复核（S3.4）：确认未兑现清单防误报，默认关
    editor_diff_revise: bool = feature_default("editor_diff_revise") # 编辑质检 diff 式修正（REQ-token优化 P1-6）
    outline_multi_candidate: bool = feature_default("outline_multi_candidate")  # P1-3-B 多版本候选
    # ---- 门禁质检正向影响（REQ-门禁质检正向影响，默认见 FEATURE_FLAGS）----
    compliance_clean_rewrite: bool = feature_default("compliance_clean_rewrite")  # P0-1 合规删旧稿重写
    compliance_education: bool = feature_default("compliance_education")          # P0-2 合规首次教育
    diag_feedback: bool = feature_default("diag_feedback")                        # P0-3 质检诊断回喂
    good_pool_layer: bool = feature_default("good_pool_layer")                    # P0-4 good 分层入账
    good_src_isolation: bool = feature_default("good_src_isolation")              # P0-4 good 来源隔离
    good_rotate: bool = feature_default("good_rotate")                            # P0-4 good 采样轮换
    style_homogeneity_check: bool = feature_default("style_homogeneity_check")    # P0-4 手法/句式同质度
    hook_positive_anchor: bool = feature_default("hook_positive_anchor")          # P0-5 追更欲正向锚+streak
    hook_streak_freeze: bool = feature_default("hook_streak_freeze")              # P0-5 streak 容错
    reflexion_note: bool = feature_default("reflexion_note")                      # P1-1 Reflexion 反思笔记
    enhance_pass: bool = feature_default("enhance_pass")                          # P1-2 StageGate 增强旁路
    suggestion_lib: bool = feature_default("suggestion_lib")                      # P1-3 建议指令库
    beat_positive_supply: bool = feature_default("beat_positive_supply")          # P1-4 BeatGate 正向供给
    repetition_direction: bool = feature_default("repetition_direction")          # P2-1 重复正向替换供给
    # ---- REQ-词表换LLM 批次一（2026-10-28）：4 处写死语义词表换 LLM 语义判断，词表保留确定性兜底 ----
    llm_semantic_beats: bool = feature_default("llm_semantic_beats")              # 节拍序列 LLM 语义抽取（重演检测），失败回退词表
    llm_semantic_beat_gate: bool = feature_default("llm_semantic_beat_gate")      # Beat 门禁 LLM 语义覆盖判定，失败回退词表
    llm_semantic_scene_events: bool = feature_default("llm_semantic_scene_events")  # 场景事件 LLM 语义槽/因果/复写判定，失败回退词表
    llm_semantic_mechanism: bool = feature_default("llm_semantic_mechanism")      # 机制卡三要素 LLM 语义校验，失败回退词表
    llm_semantic_ai_taste: bool = feature_default("llm_semantic_ai_taste")        # AI 痕迹四维度 LLM 语义判定，失败回退词表+统计
    llm_semantic_panel_anchor: bool = feature_default("llm_semantic_panel_anchor")  # 面板结算事件锚点 LLM 判定，失败回退词表
    reviewer_layered: bool = feature_default("reviewer_layered")                # 质检三层链路总开关（REQ-质检三层重构），False 回退旧编排
    plot_reviewer: bool = feature_default("plot_reviewer")                     # 情节结构评委开关（L2 plot）
    plot_reviewer_every: int = feature_default("plot_reviewer_every")           # 情节评委普通模式降频（每 N 章 1 次）
    # ---- 三期产品化能力（Beat 门禁/场景体检/思维链/三分支续写）----
    beat_gate: bool = feature_default("beat_gate")                   # F1 正文对章计划 beat 覆盖自检门禁
    beat_gate_min_coverage: float = feature_default("beat_gate_min_coverage")   # F1 通过阈值
    beat_gate_warn_coverage: float = feature_default("beat_gate_warn_coverage") # F1 警告阈值
    beat_loose_match: bool = feature_default("beat_loose_match")     # F1 覆盖判定前做去标点归一（S3.2）
    beat_chapter_type: bool = feature_default("beat_chapter_type")   # F1 章型白名单：对话/情绪章降阈值或 skip（S3.2）
    beat_node_priority: bool = feature_default("beat_node_priority") # F1 节点分级：P2 不计入覆盖率分母（S3.2）
    pending_commitments: bool = feature_default("pending_commitments") # 章末承诺台账：漏兑现节点下章补偿注入（S3.1）
    scene_inspector: bool = feature_default("scene_inspector")       # F2 场景体检
    chain_of_thought: bool = feature_default("chain_of_thought")     # F4 思维链聚合
    branch_continue: bool = feature_default("branch_continue")     # F3 三分支续写
    planned_events: bool = feature_default("planned_events")       # 作者计划事件：时间线可编辑卡片 + 写章注入
    high_quality_mode: bool = True                                # 高质量模式：场景级生成 + 动态模块 + 参数分层，3元/万字（固化开启）
    custom_prompt: str = ""           # 用户自定义提示词模板（追加到system末尾）
    persona_override: str = ""        # 当前 agent 的完整人设（运行时内存态，由 webapp 从 agent_prompts 注入到 role_prompt；不落盘）
    json_schema_output: bool = feature_default("json_schema_output")  # JSON 输出约束（S4.3）：chat_json 传 response_format json_object，provider 支持时
    prefix_cache_aligned: bool = feature_default("prefix_cache_aligned")  # 前缀缓存对齐（S4.1）：稳定前缀前置 + cache_hit 埋点
    # ---- assistant：小墨AI 写作对话（REQ-小墨AI 一期；后台可覆盖）----
    assistant_enabled: bool = feature_default("assistant_enabled")                      # 小墨AI 总开关
    assistant_max_tokens: int = feature_default("assistant_max_tokens")                # 单次回复最大 token
    assistant_context_token_limit: int = feature_default("assistant_context_token_limit")  # 单轮输入 token 估算上限
    assistant_history_turns: int = feature_default("assistant_history_turns")          # 上下文保留最近 N 轮
    assistant_quota_enabled: bool = feature_default("assistant_quota_enabled")          # 配额开关（一期不生效）
    assistant_billing_enabled: bool = feature_default("assistant_billing_enabled")      # 按字数计费总开关
    assistant_require_user_key: bool = feature_default("assistant_require_user_key")    # 仅用用户自带 Key
    # ---- version：产物版本化（阶段1A）----
    versioned_product: bool = feature_default("versioned_product")           # 版本化门面总开关
    version_limit_chapter: int = feature_default("version_limit_chapter")    # 每章版本上限
    version_limit_outline: int = feature_default("version_limit_outline")    # 大纲版本上限
    version_limit_world: int = feature_default("version_limit_world")        # 世界观版本上限
    unified_generate: bool = feature_default("unified_generate")             # Agent 统一入口全局回退开关（阶段1B）
    agent_run_daily_limit: int = feature_default("agent_run_daily_limit")    # 单项目每日 Agent run 上限（0=不限，P2-F2）
    # ---- R34 批次 0：R35–R43 新能力开关（默认全关；关闭态与当前行为逐字一致）----
    topic_solution: bool = feature_default("topic_solution")                    # R35 选题方案卡
    polish_tiers: bool = feature_default("polish_tiers")                        # R36 分层润色
    polish_rule_check: bool = feature_default("polish_rule_check")              # R36 润色规则层检查（受 polish_tiers 门控）
    author_archive: bool = feature_default("author_archive")                    # R37 设定档案与素材库
    outline_genre_templates: bool = feature_default("outline_genre_templates")  # R38 体裁大纲模板
    outline_lint: bool = feature_default("outline_lint")                        # R38 大纲结构校验
    chapter_multiversion: bool = feature_default("chapter_multiversion")        # R39 正文多版并行
    style_fingerprint: bool = feature_default("style_fingerprint")              # R39 文风指纹与漂移
    consistency_alert_panel: bool = feature_default("consistency_alert_panel")  # R40 写作期一致性告警
    memory_preview: bool = feature_default("memory_preview")                    # R40 记忆装配预览
    asset_pack: bool = feature_default("asset_pack")                            # R41 创作资产包
    export_preset: bool = feature_default("export_preset")                      # R42 导出预设
    export_review: bool = feature_default("export_review")                      # R42 导出复盘
    prompt_redaction: bool = feature_default("prompt_redaction")                # R43 提示词脱敏
    source_registry: bool = feature_default("source_registry")                  # R43 素材来源登记
    agent_guard: AgentGuardConfig = field(default_factory=AgentGuardConfig)  # 生产级加固配置

    @property
    def num_chapters(self) -> int:
        """目标总字数 ÷ 单章字数，向上取整，至少 1 章。"""
        return max(1, math.ceil(self.total_words / self.chapter_words))

    def effective_title(self) -> str:
        return self.title.strip() or "未命名小说"


def _apply_provider_defaults(llm: LLMConfig) -> LLMConfig:
    """用能力档案补齐 provider 名/默认模型/base_url，并回填环境变量中的 API Key。

    - provider 先归一（大小写/别名），避免 `DeepSeek` 绕过能力档案。
    - 平台默认模型只属于默认 provider：切到别的 provider 时视为未填，回落该
      provider 的档案默认（custom 保持为空由校验报错），避免把默认模型名带到别家端点。
    - custom 不提供任何默认 base_url/model：缺失保持为空，由 validate_llm_config
      显式报错，绝不静默回落到 api.openai.com。
    """
    llm.provider = normalize_provider(llm.provider)
    profile = resolve_profile(llm.provider) or {}
    if llm.provider != DEFAULT_LLM_PROVIDER and llm.model == DEFAULT_LLM_MODEL:
        llm.model = ""
    if not llm.model:
        llm.model = profile.get("default_model", "")
    if not llm.base_url:
        llm.base_url = profile.get("default_base_url", "")
    if not llm.api_key:
        env_key = profile.get("env_key", "")
        if env_key:
            llm.api_key = os.environ.get(env_key, "") or ""
    return llm


def validate_llm_config(llm: LLMConfig) -> list[str]:
    """LLM 配置校验（保存时 + 生成前共用），返回问题列表；空列表表示可用。

    与旧实现的差别：未知 provider、custom 缺 base_url/model 从「警告」升级为
    「阻断项」——这些配置继续运行只会打到错误端点或静默失败，必须提前说清。
    """
    issues: list[str] = []
    provider = normalize_provider(llm.provider)
    profile = resolve_profile(provider)
    if profile is None:
        return [f"未知 provider[{llm.provider}]，可选：{', '.join(PROVIDER_PROFILES)}"]
    # 归一后的名称回写，保证后续构造与校验一致（大小写/别名不再绕过能力档案）
    llm.provider = provider

    if not llm.model:
        issues.append(f"provider[{provider}] 缺少 model（custom 必须显式配置模型名）")
    if profile.get("requires_base_url") and not llm.base_url:
        issues.append(f"provider[{provider}] 缺少 base_url（自定义兼容端点必须显式配置）")
    if provider != "mock" and not llm.api_key:
        env_key = profile.get("env_key", "")
        hint = f"，可设置环境变量 {env_key}" if env_key else "，或配置用户自带 Key"
        issues.append(f"provider[{provider}] 缺少 api_key{hint}")
    if str(llm.thinking).strip().lower() not in ("auto", "on", "off"):
        issues.append(f"thinking 只能为 auto/on/off，当前：{llm.thinking}")
    if not isinstance(llm.extra_body, dict):
        issues.append("extra_body 必须是 dict（JSON 对象），不能是字符串")
    if not isinstance(llm.headers, dict):
        issues.append("headers 必须是 dict（JSON 对象），不能是字符串")
    if llm.timeout <= 0:
        issues.append("timeout 必须 > 0 秒")
    if llm.max_retries < 0:
        issues.append("max_retries 不能为负数")
    return issues


def validate_config(cfg: NovelConfig) -> list[str]:
    """配置校验，返回问题列表；空列表表示通过。"""
    issues: list[str] = []
    # 字数完全由用户决定，不做下限建议（按字数收费即可）
    if cfg.chapter_words < 20:
        issues.append("chapter_words 过小（<20），单章字数不合理")
    if cfg.memory_window < 0:
        issues.append("memory_window 不能为负数")
    issues.extend(validate_llm_config(cfg.llm))
    guard = getattr(cfg, "agent_guard", None)
    if guard is not None:
        if guard.max_loops < 1:
            issues.append("agent_guard.max_loops 必须 >= 1")
        if guard.max_tokens < 1:
            issues.append("agent_guard.max_tokens 必须 >= 1")
    return issues


def apply_guard_env_overrides(guard: AgentGuardConfig) -> AgentGuardConfig:
    """用环境变量覆盖 AgentGuardConfig（生产可按 .env 动态调阈值，不改代码）。

    支持：AGENT_GUARD_ENABLED / AGENT_GUARD_MAX_LOOPS / AGENT_GUARD_MAX_TOKENS
        / AGENT_GUARD_INPUT_CHECK / AGENT_GUARD_OUTPUT_CHECK / AGENT_GUARD_QUALITY_CHECK
        / AGENT_GUARD_SCENE_<SCENE>（如 AGENT_GUARD_SCENE_CHAPTER=150，覆盖场景限额）
    """
    def _bool_env(name: str, default: bool) -> bool:
        v = os.environ.get(name, "")
        return {"1": True, "true": True, "0": False, "false": False}.get(v.strip().lower(), default)

    def _int_env(name: str, default: int) -> int:
        v = os.environ.get(name, "").strip()
        try:
            return int(v) if v else default
        except ValueError:
            return default

    guard.enabled = _bool_env("AGENT_GUARD_ENABLED", guard.enabled)
    guard.max_loops = _int_env("AGENT_GUARD_MAX_LOOPS", guard.max_loops)
    guard.max_tokens = _int_env("AGENT_GUARD_MAX_TOKENS", guard.max_tokens)
    guard.input_check = _bool_env("AGENT_GUARD_INPUT_CHECK", guard.input_check)
    guard.output_check = _bool_env("AGENT_GUARD_OUTPUT_CHECK", guard.output_check)
    guard.quality_check = _bool_env("AGENT_GUARD_QUALITY_CHECK", guard.quality_check)
    # 场景级限额：AGENT_GUARD_SCENE_<SCENE>，如 AGENT_GUARD_SCENE_CHAPTER=150
    for scene in list(guard.scene_limits):
        guard.scene_limits[scene] = _int_env(f"AGENT_GUARD_SCENE_{scene.upper()}", guard.scene_limits[scene])
    return guard


if __name__ == "__main__":
    # python -m novel_gen.config：按功能模块打印开关清单（集中查看/排查用）
    print("功能开关注册表（FEATURE_FLAGS）· 按模块分组\n")
    for _mod in feature_modules():
        print(f"[{_mod}]")
        for _f in list_feature_flags(_mod):
            print(f"  {_f.key:36s} = {_f.default!r:<8s} {_f.desc}")
        print()

