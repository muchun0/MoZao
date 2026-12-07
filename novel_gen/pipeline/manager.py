# -*- coding: utf-8 -*-
"""
流水线编排器：把调研 → 大纲 → 人物世界观 → 逐章正文 → 导出 串成一条可断点续跑的流水线。

断点续传设计（产物驱动）：
    以「产物文件是否存在」为唯一权威来源判断进度——
    没有 research.json 就跑调研，没有 outline.json 就跑大纲，
    没有 world.json 就跑人物，已生成章节之后接着写。
    这样即使手动删了某个文件也能正确续跑，state.json 仅作展示参考。
"""
from __future__ import annotations

from ..config import NovelConfig
from ..llm.base import LLMClient
from ..llm.json_parse import parse_json_obj as _parse_json_obj
from ..research.research import ResearchEngine
from ..research.schemas import ResearchReport
from ..store.project import ProjectStore
from ..store.schemas import Chapter, ChapterPlan, Outline, ProjectState, World
from .guard import AgentGuard, AgentGuardError
from .memory import Memory
from .stages import ChapterWriter, OutlineGenerator, WorldGenerator, _strip_html_tags
from .style_anchor import extract_personal_anchor
from .templates import (continue_outline_prompt, expand_chapter_prompt,
                        expand_outline_prompt, world_from_content_prompt,
                        verify_prompt, final_review_prompt)
from .trace import TraceRecorder
from .editor import EditorReviewer
from .orchestrator import Orchestrator
from .pitfall_reconcile import reconcile_pitfall_injection as _reconcile_injection
from .pitfall_contract import contract_for, expected_params, CHANNEL_NONE
from .agents import (ResearcherAgent, ArchitectAgent, WriterAgent, ReviewerAgent,
                     ReaderAgent, StylistAgent)
from webapp.logger import get_logger

logger = get_logger("pipeline")


class NovelPipeline:
    def __init__(self, cfg: NovelConfig, store: ProjectStore, llm: LLMClient,
                 trace: TraceRecorder | None = None):
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.trace = trace
        # REQ-超长篇攻坚 S4.3：JSON 输出约束开关注入 LLM 客户端——chat_json 时 provider 支持则
        # 传 response_format json_object，消除状态抽取/质检的解析重试。
        try:
            llm.json_schema_output = bool(cfg.json_schema_output)
        except Exception:
            pass
        # 模块1/2：把全链路埋点与成本防护挂到 LLM 客户端——LLM 层模板方法
        # 自动覆盖所有调用（正文/大纲/审校/校验/重试），调用方零改动。
        if trace is not None:
            llm.recorder = trace
        # 成本防护只针对真实第三方成本：mock provider（离线测试/无 Key 冒烟）不挂 guard，
        # 避免本地假模型流程被阈值误拦，也保持离线测试行为与改造前一致。
        if str(cfg.llm.provider).lower() == "mock":
            from ..config import AgentGuardConfig
            self.guard = AgentGuard(AgentGuardConfig(enabled=False), recorder=trace)
        else:
            self.guard = AgentGuard(cfg.agent_guard, recorder=trace)
        llm.guard = self.guard
        self.memory = Memory(store, cfg.memory_window)
        # 架构总控（多Agent阶段门禁 / 冲突仲裁，REQ 多Agent协作分层优化）
        self.orchestrator = Orchestrator(cfg, store, llm, trace)
        # 多智能体角色（v2 架构）
        self.researcher = ResearcherAgent(cfg, llm, store)
        self.architect = ArchitectAgent(cfg, llm, store)
        self.writer = WriterAgent(cfg, llm, store, self.memory)
        self.reviewer = ReviewerAgent(cfg, llm, store)
        # P0-1：读者视角 Agent 作为正式角色成员实例化（正文生成侧已由 writer 注入其 persona，
        # 这里补充章间校验 `_run_verify` 的读者视角审校，见 _run_verify）
        self.reader = ReaderAgent(cfg, llm, store)
        # 写作风格角色（风格师）：项目选了风格角色时承载其文风人设与挂载技能
        self.stylist = StylistAgent(cfg, llm, store)
        # 兼容旧引用（现有方法继续用）
        self.outline_gen = OutlineGenerator(cfg, llm, store)
        self.world_gen = WorldGenerator(cfg, llm, store)
        self.chapter_writer = ChapterWriter(cfg, llm, store, self.memory)
        self.editor = EditorReviewer(llm)
        # 模块4：把埋点/防护透传给章内自校验节点（WriterAgent 内部创建的 ChapterWriter）
        try:
            if hasattr(self.writer, "_writer"):
                self.writer._writer.trace = trace
                self.writer._writer.guard = self.guard
        except Exception:
            pass
        self.chapter_writer.trace = trace
        self.chapter_writer.guard = self.guard

    def _trace_step(self, name: str, extra: dict | None = None) -> None:
        """阶段业务语义埋点（agent_step）。"""
        if self.trace is not None:
            self.trace.record_agent_step(name, extra=extra)

    def _enter_scene(self, scene: str) -> None:
        if self.guard is not None:
            self.guard.enter_scene(scene)

    # ---------- 各阶段（幂等：已存在则直接返回） ----------
    def is_expand_mode(self) -> bool:
        """是否 AI 扩写模式（跳过调研，直接用用户提供的大纲/内容）。"""
        return self.cfg.mode == "expand"

    def run_research(self, silent: bool = False) -> ResearchReport | None:
        """题材调研阶段（委托 ResearcherAgent）。"""
        self._enter_scene("research")
        self._trace_step("调研开始")
        return self.researcher.run(silent=silent)

    def run_outline(self, silent: bool = False, outline_template: str = "") -> Outline:
        self._enter_scene("outline")
        existing = self.store.load_outline()
        if existing is not None:
            # REQ-chapter-design P1：大纲复用短路下 pacing.plan_outline 从不被调用，
            # 导致 key_nodes/volume_pacing/emotion_curve 真实数据全空；这里幂等补齐（只补缺失）。
            existing = self._backfill_pacing(existing, silent=silent)
            if not silent:
                logger.info(f"[大纲] 已存在，复用：{existing.title}（{len(existing.chapters)} 章）")
            return existing
        # 扩写模式：从用户提供的大纲/简要内容生成章节大纲，跳过调研
        if self.is_expand_mode():
            return self._run_expand_outline(silent=silent)
        def _produce():
            logger.info("阶段开始: 大纲 outline（架构师）")
            self._trace_step("大纲生成开始")
            research = self.run_research(silent=True)
            res = self.architect.run_outline(
                research, silent=silent, outline_template=outline_template)
            logger.info("阶段完成: 大纲 outline（%s，%d 章）", res.title, len(res.chapters))
            self._trace_step("大纲生成完成", {"chapters": len(res.chapters)})
            return res
        # 骨架阶段准出门禁（校验并记录；大纲重生成会级联清依赖，暂不自动打回）
        return self.orchestrator.run_stage("skeleton", _produce, invalidate=None)

    def _run_expand_outline(self, silent: bool = False) -> Outline:
        """扩写模式：把用户提供的大纲/简要内容拆解为结构化章节大纲。

        分批生成：先出总纲（书名/简介/冲突/主线/分卷），再按 8 章一批生成章节，
        避免一次性输出过长 JSON 被 max_tokens 截断（DeepSeek 上限 8192）。
        """
        if not self.cfg.expand_input.strip():
            raise RuntimeError("AI 扩写模式需要提供大纲或简要内容（expand_input 为空）")
        user_input = self.cfg.expand_input.strip()
        target = self.cfg.num_chapters
        batch_size = self.outline_gen._BATCH_SIZE
        logger.info("阶段开始: 扩写大纲（expand_input %d 字，目标 %d 章，分批 %d 章/批）",
                    len(user_input), target, batch_size)

        # 第一批：总纲（不含章节）
        head_system, head_user = expand_outline_prompt(self.cfg, user_input, batch=None)
        head = self.llm.chat_json(head_system, head_user, temperature=0.7, max_tokens=8192)
        title = head.get("title") or self.cfg.effective_title()
        intro = head.get("intro", "")
        core_conflict = head.get("core_conflict", "")
        main_line = head.get("main_line", "")
        from ..store.schemas import Volume
        volumes = [Volume.from_dict(v) for v in (head.get("volumes") or []) if isinstance(v, dict)]

        # 分批生成章节
        chapters: list[ChapterPlan] = []
        prev_summary = ""
        for start in range(1, target + 1, batch_size):
            end = min(start + batch_size - 1, target)
            if not silent:
                logger.info(f"  [扩写大纲分批] 第 {start}—{end} 章 ...")
            sys_p, usr_p = expand_outline_prompt(
                self.cfg, user_input, batch=(start, end, prev_summary),
            )
            data = self.llm.chat_json(sys_p, usr_p, temperature=0.7, max_tokens=8192)
            batch_chapters = [ChapterPlan.from_dict(c) for c in data.get("chapters", [])]
            for i, c in enumerate(batch_chapters):
                c.no = start + i
            chapters.extend(batch_chapters)
            recent = batch_chapters[-3:]
            prev_summary = "；".join(
                f"第{c.no}章《{c.title}》：{c.goal}" for c in recent
            )

        outline = Outline(
            title=title, intro=intro, core_conflict=core_conflict,
            main_line=main_line, volumes=volumes, chapters=chapters,
        )
        outline = self.outline_gen._normalize(outline)
        # REQ-chapter-design P1：扩写路径全程不跑 pacing.plan_outline，三字段全空；
        # 落盘前幂等补齐（只补缺失，不覆盖 LLM 已产出的章节设计）。
        outline = self._backfill_pacing(outline, silent=silent)
        self.store.save_outline(outline)
        if not silent:
            logger.info(f"[扩写大纲完成] {outline.title}｜共 {len(outline.chapters)} 章")
        logger.info("阶段完成: 扩写大纲（%s，%d 章）", outline.title, len(outline.chapters))
        return outline

    def run_timeline(self, silent: bool = False) -> None:
        """大纲生成后，自动设计时间线结构。幂等：已有则跳过。"""
        outline = self.store.load_outline()
        if outline is None:
            return
        if outline.timelines:
            if not silent:
                logger.info(f"[时间线] 已存在，复用：{len(outline.timelines)} 条")
            return
        try:
            from .templates import timeline_design_prompt
            from ..store.schemas import Timeline
            sys_t, user_t = timeline_design_prompt(
                self.cfg, self.cfg.genre, outline.title, outline.intro, len(outline.chapters)
            )
            raw = self.llm.chat(sys_t, user_t, temperature=0.4, max_tokens=1000)
            import json
            t = raw.strip()
            if t.startswith("```"):
                lines = t.splitlines()
                if lines and lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                t = "\n".join(lines).strip()
            data = json.loads(t)
            outline.timelines = [Timeline.from_dict(x) for x in data.get("timelines", [])]
            # 给每章标注时间线（简单轮询：主线占60%，支线穿插）
            if outline.timelines:
                main_name = outline.timelines[0].name
                for i, ch in enumerate(outline.chapters):
                    # 默认主线，每5章插一条支线
                    ch.timeline = main_name
                if len(outline.timelines) > 1:
                    side = outline.timelines[1]
                    for i, ch in enumerate(outline.chapters):
                        if (i + 1) % 4 == 0:  # 每4章插一章支线
                            ch.timeline = side.name
            self.store.save_outline(outline)
            if not silent:
                logger.info(f"[时间线] 设计完成：{len(outline.timelines)} 条")
            logger.info("时间线设计完成：%d 条", len(outline.timelines))
        except Exception as e:
            logger.warning("时间线设计失败（不阻塞）: %s", e)

    def run_units(self, silent: bool = False) -> None:
        """时间线设计后，按3章一个副本拆分叙事单元。幂等：已有则跳过。"""
        outline = self.store.load_outline()
        if outline is None:
            return
        if outline.units:
            if not silent:
                logger.info(f"[副本结构] 已存在，复用：{len(outline.units)} 个")
            return
        try:
            from .templates import unit_design_prompt
            from ..store.schemas import StoryUnit
            sys_u, user_u = unit_design_prompt(
                self.cfg, self.cfg.genre, outline.title, outline.intro,
                len(outline.chapters), outline.timelines
            )
            raw = self.llm.chat(sys_u, user_u, temperature=0.4, max_tokens=2000)
            import json
            t = raw.strip()
            if t.startswith("```"):
                lines = t.splitlines()
                if lines and lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                t = "\n".join(lines).strip()
            data = json.loads(t)
            outline.units = [StoryUnit.from_dict(x) for x in data.get("units", [])]
            self.store.save_outline(outline)
            if not silent:
                logger.info(f"[副本结构] 设计完成：{len(outline.units)} 个副本")
            logger.info("副本结构设计完成：%d 个", len(outline.units))
        except Exception as e:
            logger.warning("副本结构设计失败（不阻塞）: %s", e)

    def run_world(self, silent: bool = False) -> World:
        """人物/世界观（底层锚点）阶段，经 StageGate 准出门禁（REQ 多Agent协作分层优化）。"""
        self._enter_scene("world")

        def _produce():
            existing = self.store.load_world()
            if existing is not None:
                if not silent:
                    logger.info(f"[人物/世界观] 已存在，复用：{len(existing.characters)} 个人物，{len(existing.foreshadowing)} 条伏笔")
                return existing
            outline = self.run_outline(silent=True)
            self.run_timeline(silent=silent)
            self.run_units(silent=silent)
            research = self.store.load_research() or self.run_research(silent=True)
            logger.info("阶段开始: 人物/世界观 world（架构师）")
            self._trace_step("人物/世界观生成开始")
            result = self.architect.run_world(silent=silent)
            logger.info("阶段完成: 人物/世界观 world（%d 个人物）", len(result.characters))
            self._trace_step("人物/世界观生成完成", {"characters": len(result.characters)})
            return result

        def _invalidate():
            try:
                self.store.world_path().unlink(missing_ok=True)
                if not silent:
                    logger.info("[StageGate] world 打回重生成（已清产物）")
            except Exception:
                pass
        # 底层锚点准出门禁：金手指五要素 / 伏笔闭环 / 主题锚点不合格自动重生成
        world = self.orchestrator.run_stage("bottom_anchors", _produce, invalidate=_invalidate)
        # REQ-token优化 P1-1：world 落盘后确定性构建分章设定卡索引（零 LLM，失败降级全量注入）
        self._build_setting_cards(world, silent=silent)
        # REQ-chapter-design 一期：world+outline 齐备后确定性构建逐章设计卡（幂等，失败降级不注入）
        self._build_chapter_design(world, silent=silent)
        return world

    def _build_setting_cards(self, world: World | None, silent: bool = False) -> None:
        """P1-1：world 落盘后确定性构建分章设定卡索引（零 LLM，Python 前置处理）。
        失败/关闭/已存在 → 降级或跳过，绝不阻塞主流程。"""
        try:
            if not getattr(self.cfg, "setting_cards", True):
                return
            if self.store.load_setting_cards() is not None:
                return
            if world is None:
                return
            outline = self.store.load_outline()
            from .setting_cards import build_setting_cards
            data = build_setting_cards(self.store, world, outline)
            self.store.save_setting_cards(data)
            if data and not silent:
                logger.info(f"[设定卡索引] 已构建：{len(data.get('chapters', []))} 章")
        except Exception:
            logger.exception("分章设定卡构建失败（降级为全量注入）")

    def _backfill_pacing(self, outline, silent: bool = False):
        """REQ-chapter-design P1：幂等补齐 outline.key_nodes/volume_pacing/emotion_curve/volume_cards。

        根因（能力评估 2026-10-14 实证）：pacing.plan_outline 只挂在 ArchitectAgent.run_outline，
        而 run_outline 复用短路与 _run_expand_outline 都不调它 → 两真实项目三字段全空。
        plan_outline 本身"只补缺失不覆盖"、零 LLM，重复调用安全。失败降级不阻塞。
        REQ-写作正向引导 5.5：volume_cards（分卷卡）同走此补齐路径——旧 outline 可能
        三字段齐全但缺卷卡（老书存量数据），必须一并纳入补齐条件。
        """
        try:
            if outline is None or not getattr(outline, "chapters", None):
                return outline
            if (getattr(outline, "key_nodes", None) and getattr(outline, "volume_pacing", None)
                    and getattr(outline, "emotion_curve", None)
                    and getattr(outline, "volume_cards", None)):
                return outline
            outline, _ = self.architect.pacing.plan_outline(outline)
            self.store.save_outline(outline)
            if not silent:
                logger.info("[节奏补齐] 已补齐 key_nodes/volume_pacing/emotion_curve/volume_cards")
        except Exception:
            logger.exception("节奏字段补齐失败（降级跳过）")
        return outline

    def _build_chapter_design(self, world: World | None, silent: bool = False) -> None:
        """REQ-chapter-design 一期：world 落盘后确定性构建逐章设计卡（零 LLM，Python 前置）。
        已存在即复用（幂等）；失败/关闭/无 world → 降级跳过，绝不阻塞主流程。"""
        try:
            if not getattr(self.cfg, "chapter_design", True):
                return
            if self.store.load_chapter_design() is not None:
                return
            if world is None:
                return
            outline = self.store.load_outline()
            from .chapter_design import build_chapter_designs
            data = build_chapter_designs(self.store, world, outline)
            self.store.save_chapter_design(data)
            if data and not silent:
                logger.info(f"[章级设计卡] 已构建：{len(data.get('chapters', []))} 章")
        except Exception:
            logger.exception("章级设计卡构建失败（降级为不注入）")

    def run_editor_review(self, silent: bool = False) -> None:
        """大纲生成后执行编辑视角质检；不通过则自动修正一次。幂等：已审阅则跳过。"""
        # 扩写模式：用户已给大纲，跳过编辑质检（避免改动用户既定内容）
        if not self.cfg.editor_review or self.is_expand_mode():
            return
        if self.store.load_editor_review() is not None:
            if not silent:
                logger.info("[编辑质检] 已审阅，跳过")
            return
        outline = self.store.load_outline()
        if outline is None:
            return
        research = self.store.load_research()
        research_block = research.to_prompt_block() if research else ""
        if not silent:
            logger.info("[编辑质检] 正在审阅大纲...")
        logger.info("阶段开始: 编辑质检 editor_review")
        self._enter_scene("review")
        self._trace_step("编辑质检开始")
        review = self.editor.review(self.cfg, outline, research_block)
        self.store.save_editor_review(review.to_dict())
        # P1-3 建议指令库：把审稿建议/优先动作按手法分类沉淀进 book_memory.suggestion_lib，
        # 写章生成时注入复用（受 suggestion_lib 开关控制；失败静默降级不阻塞）。
        if getattr(self.cfg, "suggestion_lib", True):
            try:
                from .book_memory import BookMemory
                _mem = BookMemory(self.store, self.cfg)
                _mem.record_suggestions(list(review.suggestions) + list(review.priority_actions))
            except Exception:
                logger.warning("编辑建议沉淀指令库失败（降级跳过，不影响审稿）", exc_info=True)
        if not silent:
            verdict = "通过" if review.passed else "需修正"
            logger.info(f"[编辑质检] {verdict}｜评分 {review.score}/10｜问题 {len(review.issues)} 条")
            for action in review.priority_actions[:3]:
                logger.info(f"  → {action}")
        logger.info("阶段完成: 编辑质检（%s，评分 %.1f，问题 %d 条）",
                    "通过" if review.passed else "需修正", review.score, len(review.issues))
        if not review.passed:
            # P1-3-B 多版本候选（Sudowrite 式）：审稿未通过时生成 2-3 个不同侧重
            # 的修订候选存 store，由用户在前端挑选，而非自动采用单一 diff。
            # 受 outline_multi_candidate 开关控制；关 → 保持自动修正。
            if getattr(self.cfg, "outline_multi_candidate", True):
                try:
                    _cands = self.editor.revise_candidates(
                        self.cfg, outline, review, research_block)
                    self.store.save_outline_candidates(_cands)
                    logger.info("编辑质检生成 %d 个修订候选，待用户挑选", len(_cands))
                except Exception:
                    logger.exception("多版本候选生成失败（降级为自动修正）")
                    revised = self.editor.revise(self.cfg, outline, review, research_block)
                    if revised is not outline:
                        self.store.save_outline(revised)
                return
            if not silent:
                logger.info("[编辑质检] 正在自动修正大纲...")
            logger.info("编辑质检未通过，自动修正大纲")
            revised = self.editor.revise(self.cfg, outline, review, research_block)
            if revised is not outline:  # 修正成功
                self.store.save_outline(revised)
                if not silent:
                    logger.info(f"[编辑质检] 大纲已修正：{revised.title}（{len(revised.chapters)} 章）")
                logger.info("大纲修正完成（%s，%d 章）", revised.title, len(revised.chapters))

    def write_chapter(self, no: int, silent: bool = False) -> Chapter:
        self._enter_scene("chapter")
        outline = self.store.load_outline()
        # REQ-写作正向引导 5.5：写章前幂等补齐卷卡（老书存量 outline 无 volume_cards
        # 时，续写/重生成章节也必须吃到卷目标传导；plan_outline 只补缺失，幂等安全）
        outline = self._backfill_pacing(outline, silent=silent)
        if outline is None or no > len(outline.chapters):
            raise RuntimeError(f"大纲不存在或章节号越界（{no}/{len(outline.chapters) if outline else 0}）")
        plan = outline.chapters[no - 1]
        # 是否为全书最后一章（按大纲实际章节数判断，而非配置目标数——
        # 模型可能只生成了 N-1 章，最后一章也必须是完整结局）
        is_final = no == len(outline.chapters)
        # 确保人物/世界观已生成，正文才有设定库可注入
        if self.store.load_world() is None:
            self.run_world(silent=silent)
        else:
            # REQ-token优化 P1-1：world 已存在但索引缺失时惰性构建（幂等，失败降级）
            self._build_setting_cards(self.store.load_world(), silent=silent)
        research = None
        if not self.is_expand_mode():
            research = self.store.load_research() or self.run_research(silent=True)
        logger.info("章节开始: 第 %d 章「%s」（写手）is_final=%s", no, plan.title, is_final)
        self._trace_step(f"第{no}章正文生成开始", {"title": plan.title, "is_final": is_final})
        try:
            chapter = self.writer.write_chapter(no, plan.title, plan.goal, research,
                                                silent=silent, is_final=is_final)
        except Exception:
            logger.exception("章节失败: 第 %d 章「%s」", no, plan.title)
            raise
        logger.info("章节完成: 第 %d 章「%s」（%d 字）", no, plan.title,
                    len(chapter.content) if chapter else 0)
        self._trace_step(f"第{no}章正文生成完成", {"words": len(chapter.content) if chapter else 0})
        # 断点/水位回写：Web 与 agent 单章生成不走 run()，此前只有 CLI 全流程会写
        # state.json，导致 last_chapter 长期为 0，时间线水位退到章末账本（旧章），
        # 表现为"事件全挂第 1 章"。这里按最大章号单调前进。
        try:
            cur = int(getattr(self.store.load_state(), "last_chapter", 0) or 0)
            if int(no) > cur:
                self._mark_state("writing", last_chapter=int(no))
        except Exception:
            logger.warning("state.json 水位回写失败（断点降级）: no=%d", no)

        return chapter

    def _update_character_states(self, no: int, silent: bool = False) -> bool:
        """P0-2：每章正文落盘后更新人物动态状态快照。成功/正常跳过返回 True；
        异常返回 False（失败留痕到章节提交记录，不阻塞生成）。"""
        try:
            from .character_state import extract_character_states
            world = self.store.load_world()
            ch = self.store.load_chapter(no)
            if not world or not ch or not ch.content:
                return True
            old = self.store.load_character_states()
            new = extract_character_states(self.llm, self.cfg, world, ch, no, old)
            self.store.save_character_states(new)
            return True
        except Exception:
            logger.exception("人物状态更新失败（降级跳过）: no=%d", no)
            return False

    def _update_chapter_state(self, no: int, silent: bool = False) -> bool:
        """REQ-章内自洽与机制账本：每章落盘后抽取章末状态（机制数字/人物生死/
        物品/时间/事实），供下一章承接。成功/正常跳过返回 True；异常返回 False。"""
        try:
            from .chapter_state import extract_chapter_state
            ch = self.store.load_chapter(no)
            if not ch or not ch.content:
                return True
            world = self.store.load_world()
            state = extract_chapter_state(self.llm, self.cfg, world, ch, no,
                                          old_state=self.store.load_chapter_state())
            if state:
                # 章号倒退护栏：目标章 < 已记录章时跳过覆盖（"最近一章"语义不可倒退）
                from .chapter_ledger import write_chapter_state_guarded
                status, _detail = write_chapter_state_guarded(
                    self.store, state,
                    source=getattr(self, "_ledger_source", "") or "unknown")
                self._last_chapter_state_status = status
            return True
        except Exception:
            logger.exception("章末状态抽取失败（降级跳过）: no=%d", no)
            return False

    def _update_reveal_status(self, no: int, silent: bool = False) -> bool:
        """REQ-揭示执行跟踪：每章正文落盘后，检测 world_reveals 真相锚定词是否被
        本章正文写出，累积命中章号到 reveal_status.json（供提前剧透/到点未揭示判定）。
        成功/正常跳过返回 True；异常返回 False。"""
        try:
            from .chapter_state import detect_reveal_hits
            world = self.store.load_world()
            ch = self.store.load_chapter(no)
            if not world or not ch or not ch.content:
                return True
            reveals = getattr(world, "world_reveals", None) or []
            if not reveals:
                return True
            status = self.store.load_reveal_status()
            for i, r in enumerate(reveals):
                key = str(i)
                item = status.get(key)
                if not isinstance(item, dict):
                    item = {
                        "from_ch": int(getattr(r, "from_ch", 1) or 1),
                        "content": (getattr(r, "content", "") or "")[:40],
                    }
                if detect_reveal_hits(ch.content, r):
                    hits = item.setdefault("hit_ch", [])
                    if no not in hits:
                        hits.append(no)
                status[key] = item
            self.store.save_reveal_status(status)
            return True
        except Exception:
            logger.exception("揭示执行跟踪失败（降级跳过）: no=%d", no)
            return False

    def _update_reader_ledger(self, no: int, silent: bool = False) -> bool:
        """REQ-reader-ledger：每章落盘后推进伏笔承诺状态机（回收检测）+ 爽点配额 tally。

        成功返回 True；异常返回 False（失败留痕到章节提交记录，不阻塞生成）。"""
        try:
            from .reader_ledger import ReaderLedger
            ReaderLedger(self.store, self.cfg).update_post_chapter(no)
            return True
        except Exception:
            logger.exception("读者认知账本章末推进失败（降级跳过）: no=%d", no)
            return False

    def _update_state_layer(self, no: int, silent: bool = False) -> bool:
        """REQ-R21 M1 章后入账：事件流追加 + 伏笔单一源双写对账。

        事件来源是本章 `chapter_state` 的 facts（章末账本已是抽取产物），
        这里只做**落盘与对账**，不额外调 LLM；因此写入的事件统一标 `inferred=true`
        （推定来源），时间线照实展示，不冒充因果抽取结果。
        """
        event_stream = bool(getattr(self.cfg, "event_stream", False))
        unified = bool(getattr(self.cfg, "foreshadow_unified", False))
        if not (event_stream or unified):
            return True
        ok = True
        try:
            state = self.store.load_chapter_state() or {}
        except Exception:
            logger.exception("章末账本读取失败（状态层入账跳过）: no=%d", no)
            state = {}
        chapter = int((state or {}).get("chapter") or no or 0)
        facts = [str(x).strip() for x in ((state or {}).get("facts") or []) if str(x).strip()]
        if event_stream:
            try:
                from .state.events import EventStream, derive_chapter_events
                stream = EventStream(self.store)
                names = [str(k) for k in ((state or {}).get("characters") or {}) if str(k).strip()]
                items = [str(k) for k in ((state or {}).get("items") or {}) if str(k).strip()]
                if not names or not items:
                    # 非抽取章只有确定性面板数字：用世界观人物/物品补齐参与人与物品名，
                    # 否则事件流永远没有 participants、永远没有 kind=object。
                    try:
                        world = self.store.load_world()
                        if not names:
                            names = [getattr(c, "name", "") for c in
                                     (getattr(world, "characters", None) or [])]
                        if not items:
                            items = [getattr(i, "name", "") for i in
                                     (getattr(world, "items", None) or [])]
                    except Exception:
                        logger.warning("世界观读取失败（事件参与人降级为空）: no=%d", no)
                # 章号永远取本章：账本因降频停在旧章时用本章摘要兜底，
                # 绝不再把旧章事实按旧章号反复写进事件流（时间线全挂第 1 章的根因）
                rows = derive_chapter_events(no, state, self.store.load_chapter(no),
                                            names, items)
                # 重写章另立一版：版本号不递增会让新事件 id 与旧记录撞车 → 被当成重复丢弃，
                # 账本停在旧事实（而 P2 的 diff 正读这份账本）。写完再把旧版标为被替代。
                rev = stream.next_revision(no)
                res = stream.append(rows, ch=no, allow_inferred=True,
                                    revision=rev) if rows else {}
                if res.get("written") and rev > 1:
                    marked = stream.supersede_revision(no, rev)
                    logger.info("第%d章事件重写入库 %d 条，旧版标注 %d 条 (r%02d)",
                                no, res.get("written") or 0, marked, rev)
                if res.get("rejected") and not silent:
                    logger.warning("事件流拒绝 %d 条（已留痕，不阻塞）", res["rejected"])
            except Exception:
                logger.exception("事件流追加失败（降级跳过）: no=%d", no)
                ok = False
        if unified:
            try:
                from .state.migrate import migrate
                from .state.reconcile import reconcile
                migrate(self.store)
                reconcile(self.store, at_ch=chapter)
            except Exception:
                logger.exception("伏笔单一源双写/对账失败（降级跳过）: no=%d", no)
                ok = False
        return ok

    def _commit_after_chapter(self, no: int, silent: bool = False,
                             force: bool = False, source: str = "cli") -> dict:
        """REQ-借鉴webnovel A：把每章收尾的章后入账收敛为一次统一提交。

        开关 chapter_commit=False 时回退原分散调用（各动作自带开关与降级，行为不变）；
        开启时经 ChapterCommitter 统一编排 4 个账本动作——先落提交基线、失败留痕到
        chapter_commit.json、同章幂等，并写 projection_log 供一致性体检。失败不阻塞生成。

        force=True 时跳过"已 committed 即跳过"的幂等短路，用于正文被改写后重跑账本
        （如 R1「按此改」局部改写）。source 仅用于日志与返回状态溯源（cli/web/rewrite）。
        """
        # 每次提交重置：chapter_state 的落盘状态由 _update_chapter_state 回填
        self._ledger_source = source
        self._last_chapter_state_status = ""
        if not getattr(self.cfg, "chapter_commit", True):
            # 回退：保持原分散调用语义（各动作自带开关与降级）
            if getattr(self.cfg, "character_state_tracking", True):
                self._update_character_states(no, silent=silent)
            if getattr(self.cfg, "chapter_state_tracking", True):
                self._update_chapter_state(no, silent=silent)
            if getattr(self.cfg, "reveal_tracking", True):
                self._update_reveal_status(no, silent=silent)
            if getattr(self.cfg, "reader_ledger", True):
                self._update_reader_ledger(no, silent=silent)
            if (getattr(self.cfg, "event_stream", False)
                    or getattr(self.cfg, "foreshadow_unified", False)):
                self._update_state_layer(no, silent=silent)
            return {"chapter": int(no), "status": "disabled",
                    "chapter_state_status": self._last_chapter_state_status or "disabled"}
        committer = getattr(self, "_committer", None)
        if committer is None:
            from .commit import ChapterCommitter
            committer = ChapterCommitter(self.store, self.cfg, self.trace)
            committer.add_action("character_states", self._update_character_states,
                                 enabled=getattr(self.cfg, "character_state_tracking", True))
            committer.add_action("chapter_state", self._update_chapter_state,
                                 enabled=getattr(self.cfg, "chapter_state_tracking", True))
            committer.add_action("reveal_status", self._update_reveal_status,
                                 enabled=getattr(self.cfg, "reveal_tracking", True))
            committer.add_action("reader_ledger", self._update_reader_ledger,
                                 enabled=getattr(self.cfg, "reader_ledger", True))
            committer.add_action("state_layer", self._update_state_layer,
                                 enabled=bool(getattr(self.cfg, "event_stream", False)
                                              or getattr(self.cfg, "foreshadow_unified", False)))
            self._committer = committer
        result = committer.commit_chapter(no, force=force, silent=silent)
        # 三种情形可区分：written（成功写入）/ skipped_idempotent（同章已提交跳过）
        # / skipped_backward（章号倒退护栏跳过，见 write_chapter_state_guarded）
        if result.get("status") == "skipped":
            result["chapter_state_status"] = "skipped_idempotent"
        else:
            result["chapter_state_status"] = (self._last_chapter_state_status
                                              or "not_applied")
        return result

    def commit_chapter_ledgers(self, no: int, *, force: bool = False,
                               silent: bool = True,
                               source: str = "unknown") -> dict:
        """章后账本统一提交的公共入口（Web 与 CLI 共用）。

        与 CLI `resume()` 内的章后入账同源同口径：人物状态 / 章末状态 / 揭示跟踪 /
        读者认知账本。失败降级留痕、绝不抛出——账本一致性不得阻断写章与结算。
        source 仅用于溯源日志（web_generation / rewrite_sync / cli）。
        """
        try:
            return self._commit_after_chapter(no, silent=silent, force=force,
                                              source=source)
        except Exception as exc:  # 兜底：chapter_commit=False 分支的动作异常
            logger.exception("章后账本提交异常（降级跳过）: no=%d", no)
            return {"chapter": int(no), "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"}

    def _report_reveal_issues(self, silent: bool = False) -> None:
        """REQ-揭示执行跟踪：全书完成后汇总揭示执行问题（提前剧透 fatal /
        到点未揭示 major），写日志与 trace；异常降级，不阻塞导出与结算。"""
        try:
            from .validator import check_reveal_execution
            world = self.store.load_world()
            if not world:
                return
            status = self.store.load_reveal_status()
            done, _total = self.progress()
            issues = check_reveal_execution(world, done, status)
            if not issues:
                return
            for it in issues:
                logger.warning("揭示执行校验: [%s] %s（建议：%s）",
                               it.severity, it.desc, it.suggestion or "-")
            self._trace_step("reveal_check", {"issues": [it.to_dict() for it in issues]})
        except Exception:
            logger.exception("揭示执行校验失败（降级跳过）")

    def _run_verify(self, chapter_no: int, silent: bool = False) -> None:
        """每 verify_every 章跑一次全局一致性校验（REQ-token优化 P1-5）。

        默认合并为 1 次调用（verify_combined_prompt 输出一致性/读者/编辑三类结果），
        输入不再把世界观与摘要重复喂 3 遍；verify_combined=False 时回退原 3 连调用。
        只写 issues 文件，不改已生成章节。
        """
        try:
            summaries = self.store.load_summaries()
            recent = [s for s in summaries if int(s.get("no", 0)) <= chapter_no][-3:]
            world = self.store.load_world()
            world_text = ""
            if world is not None:
                world_text = (world.world_view or "") + "\n" + "; ".join(
                    f"{c.name}({c.role})" for c in (world.characters or []) if c.name
                )
            ch = self.store.load_chapter(chapter_no)
            chapter_text = ch.content if (ch and ch.content) else ""
            if getattr(self.cfg, "verify_combined", True):
                from .templates import verify_combined_prompt
                # P0-1：把 ReaderAgent 角色底色注入读者视角检查（persona 含 reader.md +
                # reader 专属技能，DB 不可用时返回空串不影响）
                try:
                    reader_persona = self.reader.persona_prefix()
                except Exception:
                    reader_persona = ""
                sys_v, user_v = verify_combined_prompt(
                    self.cfg, chapter_no,
                    [s["summary"] for s in recent], world_text, chapter_text[:2000],
                    reader_persona=reader_persona,
                )
                raw = self.llm.chat(sys_v, user_v, temperature=0.3, max_tokens=1600)
                data = _parse_json_obj(raw)
                issues = data.get("issues") or []
                if issues:
                    self.store.append_verify_issues(chapter_no, issues)
                    if not silent:
                        logger.info(f"  [校验] 第{chapter_no}章后发现 {len(issues)} 个一致性问题，已记录供后续章节修正")
                    logger.info("一致性校验: 第%d章后发现 %d 个问题", chapter_no, len(issues))
                reader = data.get("reader") or {}
                r_issues = reader.get("issues") or []
                if reader.get("confused") or r_issues:
                    self.store.append_verify_issues(chapter_no, r_issues)
                    if not silent:
                        logger.info(f"  [自检] 第{chapter_no}章后读者视角发现信息传递问题")
                editor = data.get("editor") or {}
                score = editor.get("score", 5)
                churn = editor.get("reader_churn_risk", "中")
                if not silent:
                    logger.info(f"  [编辑审稿] 第{chapter_no}章评分: {score}/10 弃书风险: {churn}")
                logger.info("编辑审稿: 第%d章 score=%s churn=%s", chapter_no, score, churn)
                self._trace_step(f"第{chapter_no}章编辑审稿", {"score": score, "churn": churn})
                try:
                    _sc = int(score)
                except (TypeError, ValueError):
                    _sc = 5
                e_issues = editor.get("issues") or []
                if _sc < 5 or churn == "高":
                    if e_issues:
                        self.store.append_verify_issues(chapter_no, e_issues)
            else:
                # 回退：原 3 连调用（verify_combined=False）
                sys_v, user_v = verify_prompt(self.cfg, [s["summary"] for s in recent], world_text)
                raw = self.llm.chat(sys_v, user_v, temperature=0.3, max_tokens=800)
                data = _parse_json_obj(raw)
                issues = data.get("issues", [])
                if issues:
                    self.store.append_verify_issues(chapter_no, issues)
                    if not silent:
                        logger.info(f"  [校验] 第{chapter_no}章后发现 {len(issues)} 个一致性问题，已记录供后续章节修正")
                    logger.info("一致性校验: 第%d章后发现 %d 个问题", chapter_no, len(issues))
                from .templates import blind_check_prompt
                sys_b, user_b = blind_check_prompt(
                    self.cfg, chapter_no,
                    [s["summary"] for s in recent],
                    world_text,
                )
                raw_b = self.llm.chat(sys_b, user_b, temperature=0.3, max_tokens=500)
                b_data = _parse_json_obj(raw_b)
                if b_data.get("confused") or b_data.get("issues"):
                    self.store.append_verify_issues(chapter_no, b_data.get("issues", []))
                    if not silent:
                        logger.info(f"  [自检] 第{chapter_no}章后读者视角发现信息传递问题")
                from .templates import editor_review_text_prompt
                if ch and ch.content:
                    sys_e, user_e = editor_review_text_prompt(
                        self.cfg, chapter_no, ch.title, ch.content,
                        [s["summary"] for s in recent],
                    )
                    raw_e = self.llm.chat(sys_e, user_e, temperature=0.3, max_tokens=800)
                    e_data = _parse_json_obj(raw_e)
                    score = e_data.get("score", 5)
                    churn = e_data.get("reader_churn_risk", "中")
                    if not silent:
                        logger.info(f"  [编辑审稿] 第{chapter_no}章评分: {score}/10 弃书风险: {churn}")
                    logger.info("编辑审稿: 第%d章 score=%d churn=%s", chapter_no, score, churn)
                    self._trace_step(f"第{chapter_no}章编辑审稿", {"score": score, "churn": churn})
                    if score < 5 or churn == "高":
                        e_issues = e_data.get("issues", [])
                        if e_issues:
                            self.store.append_verify_issues(chapter_no, e_issues)
        # REQ-超长篇攻坚 S2.5 L3 风格裁判：每 verify_every 章（本函数触发频率）用 LLM 比对
        # 最近章 vs 风格原点，漂移维度≥阈值 → 记录报告（后续章锚注入/质检可见），失败降级跳过。
            self._style_judge_l3(chapter_no, silent=silent)
        except Exception as e:
            logger.warning("一致性校验失败（不阻塞生成）: %s", e)

    def _style_judge_l3(self, chapter_no: int, silent: bool = False) -> None:
        """REQ-超长篇攻坚 S2.5 L3 风格裁判：每 verify_every 章用 LLM 比对最近章 vs
        风格原点（开头 1-2 章原文），输出六维差异；漂移维度≥阈值 → 记录报告（写入
        verify_issues，后续章锚注入/质检可见，等价"触发滚动锚刷新"信号），失败降级跳过。

        每 verify_every 章 1 次 LLM（约 2000-4000 token）。开关 style_judge_l3 默认开（二期全做）。
        """
        if not getattr(self.cfg, "style_judge_l3", True):
            return
        try:
            ch = self.store.load_chapter(chapter_no)
            recent_text = (getattr(ch, "content", "") or "")[:2500]
            if len(recent_text.strip()) < 300:
                return
            origin = ""
            for c in (1, 2):
                cc = self.store.load_chapter(c)
                ct = (getattr(cc, "content", "") or "").strip()
                if len(ct) >= 200:
                    origin = ct[:2500]
                    break
            if not origin:
                return
            sys_j = ("你是文风一致性裁判。比对【风格原点】与【最近章】，判断六维是否发生漂移。"
                     "只输出 JSON：{\"drifted\": [\"维度1\",\"维度2\"], \"summary\": \"简短结论\"}。"
                     "维度从【句长、词汇、叙述视角、对话占比、情绪节奏、隐喻密度】中选；"
                     "某维只有明显偏离原点才算漂移，轻微差异不要列入。")
            user_j = (f"【风格原点】\n{origin}\n\n"
                      f"【最近章（第{chapter_no}章）】\n{recent_text}")
            raw = self.llm.chat(sys_j, user_j, temperature=0.2, max_tokens=500)
            data = _parse_json_obj(raw)
            drifted = [str(d) for d in (data.get("drifted") or []) if str(d).strip()]
            th = max(1, int(getattr(self.cfg, "style_judge_drift_threshold", 2) or 2))
            if len(drifted) >= th:
                summary = str(data.get("summary", "") or "")
                self.store.append_verify_issues(chapter_no, [{
                    "type": "文风漂移-L3（LLM裁判）",
                    "detail": f"漂移维度 {len(drifted)} 个：{'、'.join(drifted)}。{summary}",
                    "level": "中改",
                }])
                if not silent:
                    logger.info(f"  [风格裁判] 第{chapter_no}章文风漂移 {len(drifted)} 维，已记录触发再锚定")
                self._trace_step(f"第{chapter_no}章风格裁判", {"drifted": drifted, "summary": summary})
        except Exception as e:
            logger.warning("L3 风格裁判失败（降级跳过）: %s", e)


    def _run_final_review(self, silent: bool = False) -> None:
        """P2-2 全书终审：整本书写完后的终审编辑（final_review 开关或高质量模式开启时）。
        结果写 final_review.json；失败降级不阻塞导出与结算。"""
        try:
            final_on = getattr(self.cfg, "final_review", False) or getattr(self.cfg, "high_quality_mode", False)
            if not final_on:
                return
            outline = self.store.load_outline()
            chapters = self.store.list_chapters()
            if not outline or not chapters:
                return
            import time as _time
            summaries = self.store.load_summaries()
            by_no = {c.no: c.title for c in chapters}
            seen = {int(s.get("no", 0)) for s in summaries}
            lines = [f"第{s.get('no','')}章《{by_no.get(s.get('no'), '')}》：{s.get('summary','')}" for s in summaries]
            for c in chapters:
                if c.no not in seen:
                    lines.append(f"第{c.no}章《{c.title}》：")
            lines.sort(key=lambda x: int(x.split("章", 1)[0].replace("第", "")) if x.startswith("第") else 0)
            block = "\n".join(lines)
            world = self.store.load_world()
            world_text = ""
            if world is not None:
                world_text = (world.world_view or "") + "\n人物：" + "; ".join(
                    f"{c.name}（{c.role}）——{c.desc}" for c in (world.characters or []) if c.name
                )
            sys_f, user_f = final_review_prompt(self.cfg, outline, block, world_text)
            data = self.llm.chat_json(sys_f, user_f, temperature=0.3)
            issues = data.get("issues", []) if isinstance(data, dict) else []
            ok = bool(data.get("ok", not issues))
            self.store.save_final_review({
                "checked_at": _time.time(),
                "ok": ok,
                "issues": issues[:30],
                "summary": f"全书终审：发现 {len(issues)} 个整本层面问题（{'通过' if ok else '建议修复'}）",
            })
            if not silent:
                logger.info(f"[全书终审] 完成：{len(issues)} 个整本层面问题（不阻塞导出）")
            self._trace_step("全书终审完成", {"issues": len(issues)})
        except Exception as e:
            logger.warning("全书终审失败（降级跳过，不阻塞导出）: %s", e)

    # ---------- 进度查询 ----------
    def progress(self) -> tuple[int, int]:
        """返回 (已写章节数, 总章节数)。"""
        outline = self.store.load_outline()
        total = len(outline.chapters) if outline else 0
        done = len(self.store.list_chapters())
        return done, total

    def _mark_state(self, phase: str, last_chapter: int = 0) -> None:
        state = self.store.load_state()
        state.phase = phase
        state.last_chapter = last_chapter
        state.error = ""
        outline = self.store.load_outline()
        state.total_chapters = len(outline.chapters) if outline else state.total_chapters
        self.store.save_state(state)

    # ---------- 全流程 / 续跑 ----------
    def is_continue_mode(self) -> bool:
        """续写模式：用户已有分章正文，AI 从断点续写（content_type=chapters）。"""
        return self.cfg.content_type == "chapters"

    def is_expand_existing_mode(self) -> bool:
        """扩写已有章节模式：把用户已有章节扩写到目标字数（content_type=chapters_expand）。"""
        return self.cfg.content_type == "chapters_expand"

    def _ensure_plan_graph(self, silent: bool = False) -> bool:
        """写章前编译/刷新 Plan（REQ-R24 P0/P1 接线，零 LLM）。

        不接这一步，`plan_graph` 开关打开后 `constraints_block` 只会读到空 Plan，
        整条约束注入等于没生效。重编译保留 `source=manual` 的人工卡；大纲没变时
        `save()` 不递增版本，幂等可重复调用。失败只留痕，不阻塞正文生成。
        """
        if not bool(getattr(self.cfg, "plan_graph", False)):
            return True
        try:
            from .state import plan_graph
            outline = self.store.load_outline()
            if outline is None:
                logger.warning("Plan 编译跳过：大纲不存在")
                return False
            world = self.store.load_world()
            existing = plan_graph.load(self.store)
            plan = plan_graph.compile_from_outline(outline, world,
                                                   keep_existing=True, existing=existing)
            version = plan_graph.save(self.store, plan)
            check = plan_graph.validate(plan, world)
            logger.info("Plan 编译完成: v%s，%d 条约束（结构问题 %d 条）",
                        version, len(plan.get("constraints") or []),
                        len(check.get("issues") or []))
            if not silent:
                logger.info("[Plan] v%s %d 条约束", version,
                            len(plan.get("constraints") or []))
            return True
        except Exception:
            logger.exception("Plan 编译失败（本章约束注入降级为空）")
            return False

    def resume(self, silent: bool = False) -> None:
        """从当前进度继续：缺失产物即生成，已生成章节自动跳过。"""
        if not silent:
            self._print_plan()
        logger.info("流水线开始: 《%s》mode=%s content_type=%s total_words=%d",
                    self.cfg.effective_title(), self.cfg.mode, self.cfg.content_type, self.cfg.total_words)
        if self.is_continue_mode():
            self._resume_continue(silent=silent)
            return
        if self.is_expand_existing_mode():
            self.run_expand_existing(silent=silent)
            return

        research = self.run_research(silent=silent)
        self._mark_state("outline")
        outline = self.run_outline(silent=silent)
        self._mark_state("editor_review")
        self.run_editor_review(silent=silent)
        self._mark_state("world")
        self.run_world(silent=silent)
        self._ensure_plan_graph(silent=silent)
        self._mark_state("writing")

        done, total = self.progress()
        for no in range(done + 1, total + 1):
            self.write_chapter(no, silent=silent)
            self._mark_state("writing", last_chapter=no)
            # REQ-借鉴webnovel A：章后入账收敛为一次统一提交（落基线/失败留痕/幂等/投影日志）
            self._commit_after_chapter(no, silent=silent)
            # 高质量模式：每 verify_every 章跑一次全局一致性校验（REQ-token优化 P1-5，原每 3 章），结果只影响后续章节
            _v_every = max(1, int(getattr(self.cfg, "verify_every", 5) or 5))
            if getattr(self.cfg, 'high_quality_mode', False) and no % _v_every == 0 and no < total:
                self._run_verify(no, silent=silent)

        self._mark_state("done", last_chapter=total)
        # REQ-揭示执行跟踪：全书完成后汇总揭示执行问题（提前剧透/到点未揭示），写 trace 与日志
        self._report_reveal_issues(silent)
        self._write_design_reports(silent)
        self._run_final_review(silent=silent)
        if not silent:
            logger.info(f"\n全部 {total} 章生成完毕。")
        logger.info("流水线完成: 《%s》共 %d 章", self.cfg.effective_title(), total)

    # ---------- 续写 / 扩写已有内容 ----------
    def _user_chapters(self) -> list[Chapter]:
        """已入库的用户手写章节（source=user）。"""
        return [c for c in self.store.list_chapters() if c.source == "user"]

    def _prepare_user_chapters(self, silent: bool = False) -> None:
        """为用户章节生成摘要并写入记忆库（续写衔接用）。幂等：已有摘要跳过。"""
        for ch in self._user_chapters():
            if ch.summary:
                continue
            summary = self.chapter_writer._gen_summary(ch.no, ch.title, ch.content)
            if summary:
                ch.summary = summary
                self.store.save_chapter(ch)
                self.store.append_summary(ch.no, summary)
        if not silent:
            logger.info(f"[续写准备] 用户章节摘要：{len(self._user_chapters())} 章已就绪")

    def _world_from_content(self, silent: bool = False) -> World:
        """续写模式：基于用户正文提炼世界观/人物卡/伏笔（幂等：world.json 存在则复用）。"""
        existing = self.store.load_world()
        if existing is not None:
            if not silent:
                logger.info(f"[设定提炼] 已存在，复用：{len(existing.characters)} 个人物")
            return existing
        block = "\n\n".join(
            f"第{c.no}章《{c.title}》\n{c.content[:1500]}" for c in self._user_chapters()
        )
        logger.info("阶段开始: 设定提炼 world_from_content")
        system, user = world_from_content_prompt(self.cfg, block)
        data = self.llm.chat_json(system, user, temperature=0.7, max_tokens=8192)
        world = World.from_dict(data)
        if not world.world_view:
            world.world_view = f"{self.cfg.genre}题材原创世界观"
        self.store.save_world(world)
        if not silent:
            logger.info(f"[设定提炼完成] {len(world.characters)} 个人物，{len(world.foreshadowing)} 条伏笔")
        logger.info("阶段完成: 设定提炼 world_from_content")
        return world

    def _continue_outline(self, silent: bool = False) -> Outline:
        """续写模式大纲：用户章（标题取自文件）+ AI 规划的后续章。幂等：大纲含续写规划则复用。"""
        existing = self.store.load_outline()
        if existing is not None and len(existing.chapters) > len(self._user_chapters()):
            if not silent:
                logger.info(f"[续写大纲] 已存在，复用：{len(existing.chapters)} 章")
            return existing
        user_chs = self._user_chapters()
        user_block = "\n".join(
            f"第{c.no}章《{c.title}》：{c.content[:200]}" for c in user_chs
        )
        remain = max(1, self.cfg.num_chapters - len(user_chs))
        logger.info("阶段开始: 续写大纲 continue_outline（剩余 %d 章）", remain)
        system, user = continue_outline_prompt(self.cfg, user_block, remain)
        data = self.llm.chat_json(system, user, temperature=0.7, max_tokens=8192)
        plans = []
        for i, c in enumerate(data.get("chapters", []), start=1):
            title = (c.get("title") or "").strip() or f"第{len(user_chs) + i}章"
            goal = (c.get("goal") or "").strip() or "推进主线剧情，制造冲突并留下悬念。"
            plans.append(ChapterPlan(no=len(user_chs) + i, title=title, goal=goal))
        if not plans:
            raise RuntimeError("续写大纲未生成任何后续章节")
        # 用户章：标题取自文件，goal 留空（diff 不误报）
        for i, c in enumerate(user_chs, start=1):
            plans.insert(0, ChapterPlan(no=i, title=c.title or f"第{i}章", goal=""))
        outline = Outline(title=existing.title if existing else self.cfg.effective_title(),
                          intro=existing.intro if existing else "",
                          chapters=plans)
        outline = self.outline_gen._normalize(outline)
        self.store.save_outline(outline)
        if not silent:
            logger.info(f"[续写大纲完成] 共 {len(outline.chapters)} 章（用户 {len(user_chs)} 章 + 续写 {remain} 章）")
        logger.info("阶段完成: 续写大纲（共 %d 章）", len(outline.chapters))
        return outline

    def _resume_continue(self, silent: bool = False) -> None:
        """续写流程：用户章摘要 → 设定提炼 → 续写大纲 → 从断点逐章续写。"""
        self._mark_state("outline")
        self._prepare_user_chapters(silent=silent)
        self._mark_state("world")
        self._world_from_content(silent=silent)
        self._mark_state("writing")
        outline = self._continue_outline(silent=silent)
        done, total = self.progress()
        for no in range(done + 1, total + 1):
            self.write_chapter(no, silent=silent)
            self._mark_state("writing", last_chapter=no)
        self._mark_state("done", last_chapter=total)
        self._write_design_reports(silent)
        self._run_final_review(silent=silent)
        if not silent:
            logger.info(
                f"\n续写完成：用户 {len(self._user_chapters())} 章 + "
                f"AI {total - len(self._user_chapters())} 章，共 {total} 章。")
        logger.info("续写流水线完成: 《%s》共 %d 章", self.cfg.effective_title(), total)

    def _write_design_reports(self, silent: bool = False) -> None:
        """成果整合（REQ 多Agent协作分层优化，阶段E）：全书完成后落盘 4 份设计文档。
        失败降级不阻塞导出与结算。问题来源：对当前产物跑一次底层锚点/骨架/节奏校验。"""
        try:
            from .report import write_reports
            world = self.store.load_world()
            outline = self.store.load_outline()
            if world is None or outline is None:
                return
            collected = []
            try:
                v = self.orchestrator.validator
                collected += v.validate_stage("bottom_anchors", world)
                collected += v.validate_stage("skeleton", outline)
                collected += v.validate_stage("pacing", outline)
            except Exception:
                collected = []
            paths = write_reports(self.store, world, outline, issues=collected,
                                  arbitrations=self.orchestrator.arbitrations)
            if paths and not silent:
                logger.info(f"[成果整合] 已生成设计文档 {len(paths)} 份 → design/")
        except Exception:
            pass

    def _with_stylist(self, system: str) -> str:
        """正文生成统一叠加风格角色人设（项目选了风格角色时）。"""
        if self.stylist.is_active:
            persona = self.stylist.persona_prefix()
            if persona:
                return f"{persona}\n\n{system}"
        return system

    def run_expand_existing(self, silent: bool = False) -> None:
        """扩写已有章节：对用户章节（或 expand_targets 指定章节）扩写到单章目标字数。
        保留原剧情/对话/人设，只扩充细节；扩写后覆盖正文并重生成摘要。"""
        self._prepare_user_chapters(silent=silent)
        self._world_from_content(silent=silent)
        targets = [int(x) for x in (self.cfg.expand_targets or [])]
        user_chs = self._user_chapters()
        if not user_chs:
            raise RuntimeError("扩写模式需要用户已有章节（未在创建时写入）")
        if targets:
            chapters = [c for c in user_chs if c.no in targets]
        else:
            chapters = user_chs
        if not chapters:
            logger.warning("扩写范围为空: targets=%s", targets)
            return
        target_words = max(self.cfg.chapter_words, 500)
        # REQ-双锚风格锚定：循环外提取个人旧稿锚（有 user_edited 章才非空）+ 题材锚
        # S2.1 双锚开关治理：双锚开关默认全关——关时传空串不注入（默认路径零变化）
        personal_anchor = extract_personal_anchor(self.store.list_chapters()) \
            if getattr(self.cfg, "personal_style_anchor", False) else ""
        teardown_anchor = self.store.load_teardown_style_anchor() \
            if getattr(self.cfg, "teardown_style_anchor", False) else ""
        for ch in chapters:
            if len(ch.content) >= target_words:
                if not silent:
                    logger.info(f"  第{ch.no}章《{ch.title}》已达标（{len(ch.content)} 字），跳过")
                continue
            if not silent:
                logger.info(f"  扩写第{ch.no}章《{ch.title}》（{len(ch.content)} 字 → {target_words} 字）...")
            logger.info("扩写章节: no=%d from=%d to=%d", ch.no, len(ch.content), target_words)
            try:
                system, user = expand_chapter_prompt(
                    self.cfg, ch.no, ch.title, ch.content, target_words,
                    personal_anchor=personal_anchor,
                    teardown_anchor=teardown_anchor,
                    user_memory_block=self.chapter_writer._user_memory_block(),
                )
                system = self._with_stylist(system)
                # REQ-踩坑账本注入对账 - 第 3 步（P1 扩写路径 expand，契约 wired=false）：
                # 本期只观测不补注入；每章去重、不计 streak、不进 fail_fast（L1u）。
                if getattr(self.cfg, "pitfall_reconcile", True):
                    _exp_contract = contract_for("expand", self.cfg, ch.no)
                    _reconcile_injection(
                        expected=[],
                        params=dict(expected_params(_exp_contract)),
                        prompt=(system or "") + "\n" + (user or ""),
                        path_id="expand",
                        chapter_no=ch.no,
                        cfg=self.cfg,
                        store=self.store,
                        project_id=getattr(self.store, "project_id", "") or "",
                        inject_channel=CHANNEL_NONE,
                        trace=self.trace,
                    )
                text = self.llm.chat(system, user, temperature=0.8)
                text = _strip_html_tags(text)
                if len(text) > len(ch.content) + 50:
                    ch.content = text
                    new_summary = self.chapter_writer._gen_summary(ch.no, ch.title, ch.content)
                    if new_summary:
                        ch.summary = new_summary
                        self.store.append_summary(ch.no, new_summary)
                    self.store.save_chapter(ch)
                    if not silent:
                        logger.info(f"  第{ch.no}章扩写完成（{len(ch.content)} 字）")
            except Exception:
                logger.exception("扩写失败: no=%d", ch.no)
        self._mark_state("done", last_chapter=len(self.store.list_chapters()))
        self._write_design_reports(silent)
        if not silent:
            logger.info(f"\n扩写完成：共处理 {len(chapters)} 章。")
        logger.info("扩写完成: chapters=%d targets=%s", len(chapters), targets)

    def export(self, silent: bool = False):
        from pathlib import Path
        out = self.store.export_txt()
        if not silent:
            logger.info(f"[导出] {out}")
        logger.info("导出完成: %s", out)
        return Path(out)

    def _print_plan(self) -> None:
        cfg = self.cfg
        logger.info("=" * 56)
        logger.info(f"《{cfg.effective_title()}》生成计划")
        logger.info(f"  题材：{cfg.genre}｜目标 {cfg.total_words} 字 / 约 {cfg.num_chapters} 章"
              f"（每章约 {cfg.chapter_words} 字）")
        logger.info(f"  模型：{cfg.llm.provider} / {cfg.llm.model}")
        flow = "AI 扩写（用用户提供的大纲/内容直接扩写正文）" if self.is_expand_mode() \
            else "调研 → 大纲 → 编辑质检 → 人物世界观 → 逐章正文 → 导出 txt"
        logger.info(f"  流程：{flow}")
        logger.info("=" * 56)
