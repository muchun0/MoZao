# -*- coding: utf-8 -*-
"""projects_chapters路由（第四批拆分，从 server.py 迁移，逻辑未改动）。"""
from ..core import *  # noqa: F401,F403  共享状态/工具/模型/鉴权依赖
from fastapi import Body  # P2-3 申诉接口 body（core 未导出）
from .. import db  # noqa: F401  数据层
from novel_gen.pipeline.style_anchor import (
    PERSONAL_ANCHOR_HEADER, extract_personal_anchor, wrap_style_anchor)
from novel_gen.pipeline import artifact_staleness  # R13 派生记录标脏（只读）
from ..user_memory import UserMemoryService  # 用户级记忆库（跨书创作偏好继承）
from ..version_recommend import attach_chapter_recommendations
from ..config_overrides import apply_global_overrides  # 后台开关为唯一权威源（读接口同样生效）
from ..chapter_issue_service import apply_issue_rewrite  # R1「按此改」编排
from novel_gen.pipeline.chapter_ledger import sync_after_rewrite  # 档2 版本切换后账本同步
from ..chapter_quality_service import recheck_chapter_quality as _recheck_chapter_quality  # R14 单章重检
from novel_gen.pipeline.quality.checker import QualityUnavailable  # R14 模型失败 fail-closed
from novel_gen.pipeline.templates import _style_reference
import time


@app.post("/api/projects/{project_id}/chapters")
def create_chapter(project_id: str, req: dict = Body(default=None),
                   user: dict = Depends(_require_user)):
    """新建一章空白正文（手写入口）：source=user，AI 批量生成不会覆盖。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    req = req or {}
    with _LOCK:
        if project_id in _RUNS and _RUNS[project_id].thread and _RUNS[project_id].thread.is_alive():
            raise HTTPException(status_code=409, detail="该项目正在生成中，请等本批结束再手写")
    try:
        no = int(req.get("no") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="章号必须是正整数")
    if no <= 0:
        no = max((c.no for c in store.list_chapters()), default=0) + 1
    if store.load_chapter(no) is not None:
        raise HTTPException(status_code=400, detail=f"第 {no} 章已有正文，请直接打开编辑")
    outline = store.load_outline()
    total = len(outline.chapters) if outline and getattr(outline, "chapters", None) else 0
    if total and no > total:
        raise HTTPException(
            status_code=400,
            detail=f"大纲只有 {total} 章；要写第 {no} 章请先在大纲页补一章")
    title = str(req.get("title") or "").strip() or f"第{no}章"
    store.save_chapter(Chapter(no=no, title=title, content="", source="user"),
                       source="user", label="manual:create")
    logger.info("新建手写章节: uid=%d project=%s no=%d title=%s",
                user["id"], project_id, no, title)
    return {"no": no, "title": title}


@app.get("/api/projects/{project_id}/chapters/{no}/versions")
def list_chapter_versions(project_id: str, no: int, user: dict = Depends(_require_user)):
    """章节版本列表（REQ-章节版本化）：返回全部保留版本 + 当前选中标记 + 推荐徽章。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    # R39：多版候选可能尚未选定（无 HEAD），只要版本库有内容就允许查看版本
    if store.load_chapter(no) is None and not store.list_versions(no):
        raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")
    versions = attach_chapter_recommendations(store, no, store.list_versions(no))
    return {"no": no, "versions": versions}


@app.get("/api/projects/{project_id}/chapters/{no}/versions/group/{group_id}")
def list_chapter_version_group(project_id: str, no: int, group_id: str,
                               user: dict = Depends(_require_user)):
    """R39 多版候选组：返回同一次请求生成的全部候选版本（选中状态照旧）。

    开关关闭 → 404（新接口不生效）；组内无版本 → 404。候选未选定前不顶稿，
    这里只读既有版本索引，不新建版本文件/版本表。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "chapter_multiversion")
    versions = [v for v in store.list_versions(no)
                if str(v.get("group_id") or "") == str(group_id)]
    if not versions:
        raise HTTPException(status_code=404, detail=f"候选组 {group_id} 不存在或已淘汰")
    return {"no": no, "group_id": group_id, "versions": versions}


@app.get("/api/projects/{project_id}/style/fingerprint")
def get_style_fingerprint(project_id: str, user: dict = Depends(_require_user)):
    """R39 文风指纹：全量重建并原子写 `style_fingerprint.json`（开关关闭 404）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "style_fingerprint")
    from novel_gen.pipeline import style_fingerprint as sf
    data = sf.compute_and_save(store)
    return {"book": data.get("book") or {},
            "chapters": data.get("chapters") or {},
            "updated_at": data.get("updated_at")}


@app.get("/api/projects/{project_id}/style/drift")
def get_style_drift(project_id: str, from_ch: int, to_ch: int,
                    user: dict = Depends(_require_user)):
    """R39 文风漂移（读时算）：两章指纹差值与漂移分（开关关闭 404）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "style_fingerprint")
    from novel_gen.pipeline import style_fingerprint as sf
    try:
        return sf.drift(store, from_ch, to_ch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/projects/{project_id}/chapters/{no}/versions/{v}/select")
def select_chapter_version(project_id: str, no: int, v: int,
                           user: dict = Depends(_require_user)):
    """选中章节版本（REQ-章节版本化）：把 v{v} 复制回当前选中（HEAD）。

    版本操作只有「选择」一种语义（旧版/新版一视同仁），不再区分「回退」。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    # R39：候选版本尚未顶稿时 HEAD 为空，但版本库里已有候选，允许直接选定
    if store.load_chapter(no) is None and not store.list_versions(no):
        raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")
    _assert_not_locked(store, "chapter", no, "本章已被用户锁定，如需切换版本请先解锁")
    with _LOCK:
        if project_id in _RUNS and _RUNS[project_id].thread and _RUNS[project_id].thread.is_alive():
            raise HTTPException(status_code=409, detail="该项目正在生成中")
    ch = store.select_version(no, v)
    if ch is None:
        raise HTTPException(status_code=400, detail=f"版本 v{v} 不存在（可能已被淘汰）")
    # 档2：切换后本章正文变了，账本（摘要/人物/章末/揭示/读者）必须跟着同步。
    # 复用 R1 改写同一条路径（sync_after_rewrite）；结算语义不变，失败只留痕不阻断。
    ledger = {"status": "skipped"}
    try:
        ledger = sync_after_rewrite(store, _open_pipeline(store), no, version=v)
    except Exception as exc:
        logger.exception("版本切换后账本同步异常（版本切换已生效，账本可能落后）: "
                         "project=%s no=%d v=%d", project_id, no, v)
        ledger = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    # P2（REQ §5 验收10）：切换后账本为该版本投影，仅提示，不重放
    logger.info("章节版本选择: uid=%d project=%s no=%d v=%d ledger=%s",
                user["id"], project_id, no, v, ledger.get("chapter_state"))
    return {"no": no, "selected_version": v, "words": len(ch.content), "ledger": ledger}


@app.delete("/api/projects/{project_id}/chapters/{no}/versions/{v}")
def delete_chapter_version(project_id: str, no: int, v: int,
                           user: dict = Depends(_require_user)):
    """删除章节版本（版本质量扩展）：删除指定历史版本存档（当前选中版本不可删）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if store.load_chapter(no) is None and not store.list_versions(no):
        raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")
    _assert_not_locked(store, "chapter", no, "本章已被用户锁定，如需删除版本请先解锁")
    with _LOCK:
        if project_id in _RUNS and _RUNS[project_id].thread and _RUNS[project_id].thread.is_alive():
            raise HTTPException(status_code=409, detail="该项目正在生成中")
    ok = store.delete_version(no, v)
    if not ok:
        raise HTTPException(status_code=400, detail=f"版本 v{v} 不存在或为当前使用中版本，无法删除")
    logger.info("章节版本删除: uid=%d project=%s no=%d v=%d", user["id"], project_id, no, v)
    versions = attach_chapter_recommendations(store, no, store.list_versions(no))
    return {"no": no, "deleted_version": v, "versions": versions}


@app.post("/api/projects/{project_id}/chapters/{no}/quality-check")
def recheck_chapter_quality(project_id: str, no: int, req: dict = Body(default=None),
                            user: dict = Depends(_require_user)):
    """R14 单章重检：对指定版本补做质检，写回该版本 quality 与 review.json。

    契约：
    - version 省略/0 → 当前选中版本（无 selected 取最新）；force=false 时若该版本已有
      quality 直接复用（不调用模型，幂等）；force=true 才重跑。
    - 计费：不计平台按字数费，但会消耗模型 token（前端点击前须如实提示）。
    - 失败：模型/写盘失败返回 5xx/4xx 且不写入任何「通过」结果，可直接重试。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if store.load_chapter(no) is None:
        raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")
    _assert_not_locked(store, "chapter", no, "本章已被用户锁定，如需重新质检请先解锁")
    with _LOCK:
        if project_id in _RUNS and _RUNS[project_id].thread and _RUNS[project_id].thread.is_alive():
            raise HTTPException(status_code=409, detail="该项目正在生成中")

    req = req or {}
    try:
        version = int(req.get("version") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="version 参数不合法")
    force = bool(req.get("force"))

    try:
        pipeline = _open_pipeline(store)
        result = _recheck_chapter_quality(store, pipeline, no, version=version, force=force)
    except QualityUnavailable as exc:
        # 关键评委失败/全部评委失败：fail-closed，不写任何结果，用户可稍后重试
        logger.warning("单章重检模型不可用: project=%s no=%d v=%d reason=%s",
                       project_id, no, version, exc)
        raise HTTPException(status_code=503, detail="模型暂不可用，请稍后重试")
    except ValueError as exc:
        # 版本不存在 / 正文为空 / 无可用模型：可预期的业务失败
        raise HTTPException(status_code=422, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("单章重检失败: project=%s no=%d v=%d", project_id, no, version)
        raise HTTPException(status_code=500, detail=f"质检失败，请重试：{exc}")

    result["versions"] = attach_chapter_recommendations(store, no, store.list_versions(no))
    logger.info("单章重检: uid=%d project=%s no=%d v=%d reused=%s",
                user["id"], project_id, no, result["version"], result["reused"])
    return result


@app.post("/api/projects/{project_id}/chapters/{no}/issues/rewrite")
def rewrite_chapter_issue(project_id: str, no: int, req: dict = Body(...),
                          user: dict = Depends(_require_user)):
    """R1「按此改」：对单条改稿建议做定点局部改写，新增版本并设为当前生效版本。

    只替换命中的段落（窗口外逐字符不变），旧版本全部保留；按新增版本字数结算。
    定位失败/模型无结果时显式报错，绝不回落到整章重写。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    _assert_not_locked(store, "chapter", no, "本章已被用户锁定，如需按建议改稿请先解锁")
    with _LOCK:
        if project_id in _RUNS and _RUNS[project_id].thread and _RUNS[project_id].thread.is_alive():
            raise HTTPException(status_code=409, detail="该项目正在生成中")
    cfg = store.load_config()
    if not getattr(cfg, "targeted_rewrite", True):
        raise HTTPException(status_code=400, detail="定点改写已关闭，请先在配置中开启")

    versions = store.list_versions(no)
    selected = next((v.get("v") for v in versions if v.get("selected")), 0)
    try:
        from_v = int(req.get("version") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="version 参数不合法")
    if from_v:
        try:
            chapter = store.load_chapter_version(no, from_v)
        except ValueError:
            chapter = None
        if chapter is None:
            raise HTTPException(status_code=400, detail=f"版本 v{from_v} 不存在（可能已被淘汰）")
    else:
        chapter = store.load_chapter(no)
        if chapter is None:
            raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")

    try:
        pipeline = _open_pipeline(store)
        billing_mode = _settle_billing_mode(store)
        result = apply_issue_rewrite(
            store, pipeline, chapter, from_v or selected, req,
            billing_mode=billing_mode, project_id=project_id)
    except ValueError as exc:
        # 定位失败 / 模型无可用结果 / 内容未变化：可预期的业务失败
        raise HTTPException(status_code=422, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("按此改失败: project=%s no=%d", project_id, no)
        raise HTTPException(status_code=500, detail=f"局部改写失败：{exc}")

    version_list = attach_chapter_recommendations(store, no, store.list_versions(no))
    return {**result, "versions": version_list}


@app.post("/api/projects/{project_id}/expand-selection")
def expand_selection(project_id: str, req: dict, user: dict = Depends(_require_user)):
    """选中内容扩写/续写：基于用户选中的文本，AI扩写或续写一段。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    selected = (req.get("text") or "").strip()
    mode = req.get("mode") or "expand"  # expand=扩写 / continue=续写
    if not selected:
        raise HTTPException(status_code=400, detail="未提供选中文本")
    cfg = store.load_config()
    try:
        pipeline = _open_pipeline(store)
        llm = pipeline.llm
        if mode == "continue":
            sys = "你是一位网络小说写手。基于以下文字，自然续写一段，保持文风和情节连贯，100-300字。不要重复原文。"
        else:
            sys = "你是一位网络小说写手。将以下文字扩写得更细腻生动，增加感官细节和情绪，保持原意和文风，扩写后200-500字。"
        # REQ-双锚风格锚定：注入风格范文（建书时选的风格角色）+ 个人旧稿锚（用户人工编辑过的章节）。
        # 两者皆无则只保留原文（行为降级不报错）；个人锚为弱约束（只模仿语感，严禁抄袭内容）。
        ref = _style_reference(cfg)
        if ref:
            sys += "\n\n" + ref
        personal = extract_personal_anchor(store.list_chapters())
        if personal:
            sys += "\n\n" + wrap_style_anchor(PERSONAL_ANCHOR_HEADER, personal)
        user_msg = f"【原文】\n{selected}\n\n【请输出】"
        result = llm.chat(sys, user_msg, temperature=0.7, max_tokens=600)
    except Exception as e:
        logger.exception("选中扩写失败: project=%s", project_id)
        raise HTTPException(status_code=500, detail=f"扩写失败：{e}")
    return {"result": result, "mode": mode}


@app.get("/api/projects/{project_id}/stats/rhythm")
def rhythm_stats(project_id: str, user: dict = Depends(_require_user)):
    """节奏分析：每章字数分布+总进度。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    chapters = store.list_chapters()
    data = [{"no": c.no, "title": c.title, "words": len(c.content)} for c in chapters]
    total = sum(d["words"] for d in data)
    return {"chapters": data, "total_words": total, "chapter_count": len(data)}


@app.get("/api/projects/{project_id}/review")
def list_review(project_id: str, user: dict = Depends(_require_user)):
    """读取改稿记录 review.json，按章返回问题与改稿情况（P0-3：合并校验问题与全书汇总）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    path = store.dir / "review.json"
    if not path.exists():
        return {"items": [], "verify_issues": [], "summary": {}, "final_review": None}
    try:
        import json as _json
        data = _json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = []
    if not isinstance(data, list):
        data = []
    data.sort(key=lambda r: int(r.get("chapter", 0)))

    # P0-3：合并每 3 章一致性校验/读者自检/编辑审稿问题 + 全书汇总
    from novel_gen.pipeline.review_summary import build_review_summary
    verify_issues = store.load_verify_issues()
    summary = build_review_summary(data, verify_issues)
    final_review = store.load_final_review()
    return {"items": data, "verify_issues": verify_issues, "summary": summary,
            "final_review": final_review}


@app.post("/api/projects/{project_id}/verify/consistency")
def verify_consistency(project_id: str, user: dict = Depends(_require_user)):
    """设定一致性校验：用LLM检查最近章节是否与世界设定矛盾。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = store.load_config()
    world = store.load_world()
    try:
        pipeline = _open_pipeline(store)
        llm = pipeline.llm
        # 读最近3章内容摘要
        summaries = store.load_summaries()[-3:]
        recent = "\n".join(f"第{s['no']}章: {s['summary']}" for s in summaries)
        world_txt = ""
        if world:
            if world.world_view:
                world_txt += f"世界观: {world.world_view}\n"
            if world.characters:
                world_txt += "人物: " + "; ".join(f"{c.name}({c.role})" for c in world.characters) + "\n"
        sys = "你是小说一致性审查员。检查以下最近章节摘要是否与世界设定矛盾，列出矛盾点（如有），JSON数组返回[{problem, suggestion}]，无矛盾返回空数组。"
        result = llm.chat(sys, f"【设定】\n{world_txt}\n【最近章节】\n{recent}", temperature=0.3, max_tokens=800)
        import json
        try:
            issues = json.loads(result)
        except Exception:
            issues = []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"校验失败：{e}")
    return {"issues": issues}


@app.post("/api/projects/{project_id}/verify/logic")
def verify_logic(project_id: str, user: dict = Depends(_require_user)):
    """剧情逻辑审查：检查因果链是否断裂。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    try:
        pipeline = _open_pipeline(store)
        llm = pipeline.llm
        summaries = store.load_summaries()[-5:]
        recent = "\n".join(f"第{s['no']}章: {s['summary']}" for s in summaries)
        sys = "你是小说逻辑审查员。检查以下章节摘要的剧情因果是否合理，列出逻辑漏洞（如有），JSON数组返回[{problem, suggestion}]，无问题返回空数组。"
        result = llm.chat(sys, f"【章节摘要】\n{recent}", temperature=0.3, max_tokens=800)
        import json
        try:
            issues = json.loads(result)
        except Exception:
            issues = []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"审查失败：{e}")
    return {"issues": issues}


@app.post("/api/projects/{project_id}/verify/compliance")
def verify_compliance(project_id: str, user: dict = Depends(_require_user)):
    """网文合规检测：检查敏感/违规内容。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    try:
        pipeline = _open_pipeline(store)
        llm = pipeline.llm
        summaries = store.load_summaries()[-3:]
        recent = "\n".join(f"第{s['no']}章: {s['summary']}" for s in summaries)
        sys = "你是网文合规审核员。检查以下内容是否涉及政治敏感、色情低俗、暴力血腥、违法犯罪描写，列出风险点JSON数组[{issue, level}]，无风险返回空数组。"
        result = llm.chat(sys, f"【章节摘要】\n{recent}", temperature=0.2, max_tokens=600)
        import json
        try:
            issues = json.loads(result)
        except Exception:
            issues = []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"检测失败：{e}")
    return {"issues": issues}


@app.post("/api/projects/{project_id}/generate/alternatives")
def generate_alternatives(project_id: str, req: dict, user: dict = Depends(_require_user)):
    """多方案生成：给定章节目标，生成2-3个不同剧情走向方案。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    goal = (req.get("goal") or "").strip()
    if not goal:
        raise HTTPException(status_code=400, detail="缺少章节目标")
    try:
        pipeline = _open_pipeline(store)
        llm = pipeline.llm
        sys = "你是小说剧情策划。针对给定章节目标，提供3个不同的剧情走向方案（不同选择/冲突/转折），每个方案2-3句话。JSON数组返回[{title, description}]。"
        result = llm.chat(sys, f"【章节目标】{goal}", temperature=0.8, max_tokens=800)
        import json
        try:
            alts = json.loads(result)
        except Exception:
            alts = []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成失败：{e}")
    return {"alternatives": alts}


@app.get("/api/projects/{project_id}/chapters")
def project_chapters(project_id: str, user: dict = Depends(_require_user)):
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    chapters = store.list_chapters()
    return {
        "chapters": [
            {"no": c.no, "title": c.title, "words": len(c.content), "summary": c.summary}
            for c in chapters
        ]
    }


@app.get("/api/projects/{project_id}/chapters/{no}")
def project_chapter(project_id: str, no: int, user: dict = Depends(_require_user)):
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    ch = store.load_chapter(no)
    if not ch:
        raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")
    # R25：写作页需要 version + base_hash 做锚点乐观锁（只读补充字段，向后兼容）
    from novel_gen.store.inline_edit import content_hash, current_version
    return {"no": ch.no, "title": ch.title, "content": ch.content, "summary": ch.summary,
            "source": ch.source, "user_edited": ch.user_edited,
            "summary_stale": ch.summary_stale,
            "version": current_version(store, no), "base_hash": content_hash(ch.content)}


@app.put("/api/projects/{project_id}/chapters/{no}")
def edit_chapter(project_id: str, no: int, req: ChapterEditReq,
                 user: dict = Depends(_require_user)):
    """编辑单章：改标题/正文，可选重新生成摘要，供「人工修改后继续生成」使用。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    ch = store.load_chapter(no)
    if not ch:
        raise HTTPException(status_code=404, detail=f"章节 {no} 未生成")
    _guard_user_input(req.title, "章节标题")
    _guard_user_input(req.content, "章节正文")

    if req.title:
        ch.title = req.title
    if req.content:
        ch.content = req.content

    # 摘要处理：用户显式给 → 用之；否则若正文变了且允许 → 自动重新生成
    if req.summary:
        ch.summary = req.summary
        ch.summary_stale = False  # R25：摘要被显式刷新，落后标记清除
    elif req.regen_summary and req.content and req.content != _load_prev_content(store, no):
        new_summary = _regenerate_summary(store, ch)
        if new_summary:
            ch.summary = new_summary
            ch.summary_stale = False

    # REQ-双锚风格锚定：用户编辑保存 = 人工修订标记（个人风格锚来源）
    ch.user_edited = True
    # 用户级记忆库：人工编辑信号 → 个人文风锚跨书登记（零 LLM，失败静默降级）
    try:
        anchors = extract_personal_anchor([ch])
        if anchors:
            UserMemoryService(user["id"]).record_edits(project_id, no, anchors)
    except Exception:
        logger.exception("用户级记忆编辑信号失败（降级跳过）: project=%s no=%d",
                         project_id, no)
    # REQ-写作正向引导 5.6：用户编辑保存 = 用户认可好文风 → 入 good 账本
    # （零 LLM，失败静默降级；与 user_edited 标记同处触发）
    try:
        from novel_gen.pipeline.book_memory import BookMemory
        BookMemory(store, store.load_config()).record_good_manual(no, ch.content)
    except Exception:
        logger.exception("good 账本人工修订入账失败（降级跳过）: project=%s no=%d",
                         project_id, no)
    # REQ-章节版本化：用户编辑保存 = 追加一个 source=user 版本（不覆盖旧版）
    store.save_chapter(ch, source="user")
    if ch.summary:
        store.append_summary(no, ch.summary)
    logger.info("章节编辑: uid=%d project=%s no=%d title=%s words=%d",
                user["id"], project_id, no, ch.title, len(ch.content))
    return {"no": ch.no, "title": ch.title, "summary": ch.summary, "words": len(ch.content)}


# =====================================================================
# 三期产品化能力（2026-10-14）：场景体检 / 三分支续写 / 思维链可视化 / Beat 门禁读取
# =====================================================================

@app.get("/api/projects/{project_id}/chapters/{no}/scene-inspect")
def scene_inspect_chapter(project_id: str, no: int, user: dict = Depends(_require_user)):
    """F2 场景体检：对已生成章节做字数/事件推进/重复度/承接/钩子确定性体检。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = store.load_config()
    if not getattr(cfg, "scene_inspector", True):
        raise HTTPException(status_code=400, detail="场景体检已关闭")
    from novel_gen.pipeline.scene_inspector import inspect_chapter, collect_suggestions
    report = inspect_chapter(store, no, target_words=int(getattr(cfg, "chapter_words", 0) or 0))
    # P1-5 读时体检 → 生成反馈闭环：把 bad/warn 维度的建议沉淀进 store，
    # 下一章生成时自动携带（失败静默，不阻塞体检展示）。
    try:
        store.save_inspector_suggestions(no, collect_suggestions(report))
    except Exception:
        import logging
        logging.getLogger(__name__).warning("场景体检建议落盘失败（降级，仅展示不闭环）", exc_info=True)
    # 附带 beat 覆盖门禁结果（F1 落盘产物）
    bg = store.load_beat_gate().get(str(no))
    report["beat_gate"] = bg
    return report


@app.post("/api/projects/{project_id}/chapters/{no}/appeal")
def appeal_quality(project_id: str, no: int,
                   reason: str = Body(..., description="申诉理由"),
                   issue_type: str = Body("", description="被申诉的质检问题类型"),
                   user: dict = Depends(_require_user)):
    """P2-3 申诉撤销：用户对某章质检/合规判罚发起申诉（误判兜底）。

    申诉沉淀进 store.appeals.json；合规词表命中=疑似可能误报，作者可据此申诉。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    aid = f"a{int(time.time() * 1000)}{no}"
    store.save_appeal({
        "id": aid, "chapter": no,
        "issue_type": (issue_type or "").strip(),
        "reason": (reason or "").strip(),
        "status": "pending", "created_at": int(time.time()),
    })
    return {"appeal_id": aid, "status": "pending"}


@app.post("/api/projects/{project_id}/appeals/{appeal_id}/overturn")
def overturn_appeal(project_id: str, appeal_id: str,
                    user: dict = Depends(_require_user)):
    """P2-3 申诉撤销：把一条申诉标记为撤销（overturned），计入误判率。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    ok = store.mark_appeal_overturned(appeal_id)
    if not ok:
        raise HTTPException(status_code=404, detail="申诉不存在")
    return {"overturned": True, "misjudge": store.misjudge_rate()}


@app.get("/api/projects/{project_id}/appeals")
def list_appeals(project_id: str, user: dict = Depends(_require_user)):
    """P2-3 申诉列表 + 误判率指标（只读）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    return {"appeals": store.load_appeals(), "misjudge": store.misjudge_rate()}


def _design_for_chapter(store, no: int) -> dict:
    """读取本章设计卡（只读展示用）；缺失或异常时降级为空，不抛 5xx。"""
    try:
        dc = store.load_chapter_design() or {}
        for item in (dc.get("chapters") or []):
            if int(item.get("no") or 0) == no:
                return item.get("design") or {}
    except Exception:
        logger.warning("[ChainOfThought] 读取 chapter_design.json 失败（降级）: ch=%d", no)
    return {}


def _summary_for_chapter(store, no: int) -> str:
    """读取本章摘要（只读展示用）；缺失或异常时降级为空，不抛 5xx。"""
    try:
        chapter = store.load_chapter(no)
        return (getattr(chapter, "summary", "") or "") if chapter else ""
    except Exception:
        logger.warning("[ChainOfThought] 读取章节摘要失败（降级）: ch=%d", no)
        return ""


@app.get("/api/projects/{project_id}/chapters/{no}/chain-of-thought")
def chapter_chain_of_thought(project_id: str, no: int, user: dict = Depends(_require_user)):
    """F4 思维链可视化（只读聚合）：计划（大纲拍）→产出（拆场景）→校验（beat门禁/质检）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = store.load_config()
    if not getattr(cfg, "chain_of_thought", True):
        raise HTTPException(status_code=400, detail="思维链可视化已关闭")
    # 计划段：大纲该章字段
    plan = {}
    outline = store.load_outline()
    if outline and 1 <= no <= len(outline.chapters):
        p = outline.chapters[no - 1]
        plan = {"goal": p.goal, "core_event": p.core_event,
                "character_moves": p.character_moves, "cliffhanger": p.cliffhanger,
                "tag": getattr(p, "tag", "")}
    # 产出段：拆场景
    production = store.load_scenes().get(str(no)) or {}
    # 设计卡段 / 摘要段：只读展示，缺失为空（见上方 helper）
    design = _design_for_chapter(store, no)
    summary = _summary_for_chapter(store, no)
    # 校验段：beat 门禁 + review.json 该章最新一条
    review = {}
    bg = store.load_beat_gate().get(str(no))
    if bg:
        review["beat_gate"] = bg
    try:
        rp = store.dir / "review.json"
        if rp.exists():
            import json as _json
            for r in reversed(_json.loads(rp.read_text(encoding="utf-8"))):
                if int(r.get("chapter", 0)) == no:
                    qc = r.get("quality_check") or {}
                    review["quality"] = {"score": qc.get("score"), "passed": qc.get("passed"),
                                         "issue_count": len(r.get("issues") or [])}
                    break
    except Exception:
        logger.warning("[ChainOfThought] 读取 review.json 失败（降级）: project=%s ch=%d",
                       project_id, no)
    return {"chapter": no, "plan": plan, "production": production, "review": review,
            "design": design, "summary": summary,
            # R13：该章派生记录是否落后于当前正文（与体检页同一判定与文案）
            "staleness": artifact_staleness.analyze(store, chapter_no=no)}


_BRANCH_DIRS = [
    ("escalate", "冲突升级", "让现有冲突更激烈、矛盾直接激化、主角被逼到墙角"),
    ("foreshadow", "埋伏笔", "引出新线索/新人物/新谜团，为后文埋钩子，暂不爆发"),
    ("twist", "剧情转折", "出现意外反转，打破读者预期（身份揭露/立场突变/局势倒转）"),
]


@app.post("/api/projects/{project_id}/continue-branches")
def continue_branches(project_id: str, req: dict, user: dict = Depends(_require_user)):
    """F3 三分支续写：基于基准文本一次生成 3 个方向明显不同的续写候选。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = store.load_config()
    if not getattr(cfg, "branch_continue", True):
        raise HTTPException(status_code=400, detail="三分支续写已关闭")
    chapter_no = int(req.get("chapter_no", 0) or 0)
    base = (req.get("text") or "").strip()
    if not base and chapter_no >= 1:
        ch = store.load_chapter(chapter_no)
        base = (ch.content or "")[-600:] if ch else ""
    if not base:
        raise HTTPException(status_code=400, detail="缺少续写基准文本")
    dir_desc = "；".join(f"{i+1}) {label}：{desc}" for i, (_k, label, desc) in enumerate(_BRANCH_DIRS))
    sys = (
        "你是一位网络小说续写策划。基于给定的上文结尾，给出 3 个方向明显不同的续写分支。"
        "严格 JSON 数组返回，恰好 3 项，每项包含 direction、label、preview 三个字段，"
        "其中 direction 取值 escalate/foreshadow/twist，preview 为 150-300 字续写正文段落。"
        "三方向分别为：" + dir_desc + "。"
        "preview 必须是可直接接上上文的正文，不要解释、不要列大纲。"
    )
    try:
        pipeline = _open_pipeline(store)
        llm = pipeline.llm
        raw = llm.chat(sys, f"【上文结尾】\n{base}", temperature=0.8, max_tokens=1200)
        import json as _json, re as _re
        raw = (raw or "").strip()
        m = _re.search(r"\[.*\]", raw, _re.S)
        branches = []
        if m:
            try:
                branches = _json.loads(m.group(0))
            except Exception:
                branches = []
        branches = [b for b in (branches or []) if isinstance(b, dict) and b.get("preview")][:3]
    except Exception as e:
        logger.exception("[ContinueBranches] 三分支生成失败: project=%s", project_id)
        raise HTTPException(status_code=500, detail=f"生成失败：{e}")
    logger.info("[ContinueBranches] uid=%d project=%s ch=%d branches=%d",
                user["id"], project_id, chapter_no, len(branches))
    return {"branches": branches, "base_tail": base[-200:]}


@app.post("/api/projects/{project_id}/apply-branch")
def apply_branch(project_id: str, req: dict, user: dict = Depends(_require_user)):
    """F3 应用选中分支：默认预览模式——把选中的续写草稿记录到 continue_drafts.json，
    不自动改写章节正文（由用户在编辑器里自行粘贴，防污染既有正文链路）。

    R26 前置修复：写盘失败必须显式报错（此前吞异常仍返回 saved=True，验收会失真）。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    chapter_no = int(req.get("chapter_no", 0) or 0)
    preview = (req.get("preview") or "").strip()
    if not preview:
        raise HTTPException(status_code=400, detail="缺少分支续写内容")
    draft = {"direction": req.get("direction", ""), "label": req.get("label", ""),
             "preview": preview, "applied_at": time.time(), "origin": "tools"}
    try:
        store.save_continue_draft(chapter_no, draft)
    except Exception:
        logger.exception("[ApplyBranch] 续写草稿落盘失败: project=%s ch=%d",
                         project_id, chapter_no)
        raise HTTPException(status_code=500,
                            detail="DRAFT_WRITE_FAILED: 续写草稿写入失败，请重试")
    return {"saved": True, "chapter_no": chapter_no, "preview": preview,
            "msg": "续写草稿已记录（预览模式，未自动写入章节正文，请复制到编辑器使用）"}


@app.get("/api/projects/{project_id}/book-facts")
def get_book_facts(project_id: str, at_ch: int = 0, agent: str = "",
                   budget: int | None = None, user: dict = Depends(_require_user)):
    """REQ-R20 M0：单一只读状态视图。

    at_ch=0 表示到已写最大章；agent 为空返回完整快照，非空（writer/architect/world）
    额外返回按预算裁剪后的注入块；budget 收敛到 300–3000 字符。
    只读：不写任何源账本；快照落盘由 BookFacts 经 store.save_book_facts 原子完成。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    try:
        cfg = store.load_config()
    except Exception:
        cfg = None
    from novel_gen.pipeline.book_facts import BUDGET_MAX, BUDGET_MIN, BookFacts, empty_snapshot

    facts = BookFacts(store, cfg)
    snapshot = facts.snapshot(at_ch=at_ch)
    agent = (agent or "").strip()
    block = ""
    if agent:
        if agent not in ("writer", "architect", "world"):
            raise HTTPException(
                status_code=400,
                detail=f"未知 agent 视图: {agent}（可选 writer/architect/world）")
        if budget is not None:
            budget = max(BUDGET_MIN, min(BUDGET_MAX, int(budget)))
        block = facts.block_for(agent, at_ch=at_ch, budget=budget)
    if snapshot is None:
        snapshot = empty_snapshot(at_ch)
    return {
        "snapshot": snapshot,
        "block": block,
        "degraded": bool(facts.degraded),
        "stale": bool(snapshot.get("stale")),
        "dropped": int(facts.last_dropped or 0),
    }



@app.get("/api/projects/{project_id}/book-facts/events")
def get_book_facts_events(project_id: str, from_ch: int = 0, to_ch: int = 0,
                          thread: str = "", participant: str = "", limit: int = 100,
                          user: dict = Depends(_require_user)):
    """REQ-R21 M1：事件流查询（按章区间/线索/参与者），含 cause/effect 与消费水位。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "timeline_view")
    from novel_gen.pipeline.state.events import EventStream
    stream = EventStream(store)
    rows = stream.query_with_consumption(from_ch=from_ch, to_ch=to_ch, participant=participant,
                                        thread=thread, limit=max(1, min(int(limit or 100), 1000)))
    return {"events": [{
        "id": r.get("id"), "ch": r.get("ch"), "scene": r.get("scene"),
        "participants": r.get("participants") or [], "cause": r.get("cause"),
        "effect": r.get("effect") or [], "desc": r.get("desc"),
        "kind": r.get("kind"), "consumed_ch": r.get("consumed_ch"),
    } for r in rows], "count": len(rows)}


@app.get("/api/projects/{project_id}/book-facts/threads")
def get_book_facts_threads(project_id: str, status: str = "", level: str = "",
                           limit: int = 100, user: dict = Depends(_require_user)):
    """REQ-R21 M1：伏笔清单（唯一源 foreshadowing.json），按 due_ch 升序。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "timeline_view")
    from novel_gen.pipeline.book_facts import BookFacts
    rows = BookFacts(store, cfg).open_threads(overdue_only=False)
    if status:
        want = {s.strip() for s in str(status).split(",") if s.strip()}
        rows = [r for r in rows if str(r.get("status")) in want]
    if level:
        rows = [r for r in rows if str(r.get("level") or "main") == level]
    rows = rows[:max(1, min(int(limit or 100), 1000))]
    return {"threads": rows, "count": len(rows)}


@app.get("/api/projects/{project_id}/book-facts/timeline")
def get_book_facts_timeline(project_id: str, view: str = "chapter", at_ch: int = 0,
                            user: dict = Depends(_require_user)):
    """REQ-R21 M1：时间线三切面（chapter/thread/character），每条带章号与摘要。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "timeline_view")
    from novel_gen.pipeline.book_facts import BookFacts
    facts = BookFacts(store, cfg)
    snap = facts.snapshot(at_ch=at_ch)
    view = (view or "chapter").strip()
    if view == "thread":
        items = [{
            "key": t.get("key"), "name": t.get("name"), "summary": t.get("desc") or "",
            "ch": int(t.get("due_ch") or 0), "planted_ch": t.get("planted_ch"),
            "status": t.get("status"), "evidence_ch": t.get("evidence_ch"),
        } for t in facts.open_threads(at_ch=at_ch)]
    elif view == "character":
        items = [{
            "key": c.get("name"), "name": c.get("name"),
            "summary": "；".join(x for x in (c.get("state"), c.get("location"), c.get("goal")) if x),
            "ch": int(c.get("last_ch") or 0), "source": c.get("source"),
        } for c in (snap.get("characters") or [])]
    elif view == "chapter":
        items = [{"ch": int(e.get("ch") or 0), "summary": e.get("desc") or "",
                  "kind": e.get("kind") or "state"} for e in (snap.get("events") or [])]
    else:
        raise HTTPException(status_code=400,
                            detail=f"未知 view: {view}（可选 chapter/thread/character）")
    items.sort(key=lambda r: (int(r.get("ch") or 0), str(r.get("key") or "")))
    return {"view": view, "items": items, "count": len(items),
            "stale": bool(snap.get("stale")), "degraded": bool(facts.degraded)}


@app.get("/api/projects/{project_id}/book-facts/canon-graph")
def get_book_facts_canon_graph(project_id: str, view: str = "all", seed: str = "",
                               depth: int = 1, rel: str = "", at_ch: int = 0,
                               user: dict = Depends(_require_user)):
    """REQ-R24 G0'：每书 Canon 事实图（节点 + 带证据的边）。

    view=all 返回整图（含 sources/skipped_edges/fingerprint）；view=validate 返回
    体检结论；view=entity 按 seed（节点 id、名称或已登记别名）取单节点与相邻边；
    view=subgraph 从 seed 按 rel（默认 holds/part_of）扩散 depth 跳；
    view=impact（G1'）按 seed 回答「改这个实体影响哪些章、哪些伏笔」。
    开关 state_graph_v2 关闭时 404——与 R22 四视图并存，不互相替代。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "state_graph_v2")
    from novel_gen.pipeline.state.graph import (EDGE_RELS, SUBGRAPH_RELS,
                                                CanonGraph)
    g = CanonGraph(store, cfg)
    view = (view or "all").strip()
    if view not in ("all", "validate", "entity", "subgraph", "impact"):
        raise HTTPException(status_code=400,
                            detail=f"未知 view: {view}（可选 all/validate/entity/subgraph/impact）")
    if view == "validate":
        return g.validate(at_ch=at_ch)
    if view == "all":
        graph = g.build(at_ch=at_ch)
        return {"version": g.fingerprint(graph), "graph": graph}
    if not seed.strip():
        raise HTTPException(status_code=400, detail="view=entity/subgraph/impact 需要 seed")
    if view == "impact":
        return g.impact(entity=seed, ch=int(at_ch or 0), at_ch=at_ch)
    if view == "entity":
        rels = tuple(r for r in (rel or "").split(",") if r in EDGE_RELS) or SUBGRAPH_RELS
        return g.subgraph(seed=seed, depth=1, rels=rels, at_ch=at_ch)
    rels = tuple(r for r in (rel or "").split(",") if r in EDGE_RELS) or SUBGRAPH_RELS
    return g.subgraph(seed=seed, depth=max(1, min(int(depth or 1), 3)),
                      rels=rels, at_ch=at_ch)


@app.get("/api/projects/{project_id}/book-facts/graph")
def get_book_facts_graph(project_id: str, view: str = "all", at_ch: int = 0,
                         kind: str = "", participant: str = "", status: str = "",
                         limit: int = 2000,
                         user: dict = Depends(_require_user)):
    """REQ-R22 M2：状态图谱只读视图（canon/characters/timeline/threads 或 all）。

    与 M1 的分散查询接口并存：本接口一次给「版本 + 来源 + 四视图」，是消费方的稳定
    契约；单视图查询仍走 `/book-facts/events|threads|timeline`。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "state_graph")
    from novel_gen.pipeline.state.views import VIEWS, StateGraph
    graph = StateGraph(store, cfg)
    view = (view or "all").strip()
    if view == "all":
        return graph.snapshot(at_ch=at_ch)
    if view not in VIEWS:
        raise HTTPException(status_code=400,
                            detail=f"未知 view: {view}（可选 all/{'/'.join(VIEWS)}）")
    data = graph.view(view, at_ch=at_ch, **({"kind": kind, "participant": participant,
                                             "limit": limit} if view == "timeline"
                                            else {"status": status} if view == "threads"
                                            else {}))
    return {"view": view, "version": graph.version([view]),
            "sources": graph.sources(), "data": data}


@app.put("/api/projects/{project_id}/book-facts/planned-events")
def put_book_facts_planned_events(project_id: str, payload: dict = Body(...),
                                  user: dict = Depends(_require_user)):
    """REQ-R22 L3：保存作者在时间线上排的计划事件（全量覆盖，写前归一校验）。

    计划事件只影响「写对应章时的注入」，不改已发生事件流、不触发重生成；
    非法输入一律 400 并说明是哪一条，绝不静默丢弃。
    """
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "state_graph")
    from novel_gen.pipeline.planned_events import normalize
    try:
        items = normalize((payload or {}).get("items"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.save_planned_events(items)
    return {"items": items, "count": len(items)}


@app.get("/api/projects/{project_id}/book-facts/violations")
def get_book_facts_violations(project_id: str, severity: str = "", rule: str = "",
                              limit: int = 50, at_ch: int = 0,
                              user: dict = Depends(_require_user)):
    """REQ-R21 M1：确定性冲突清单（只报不修），每条含两侧原文与章号。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    cfg = _facts_cfg(store)
    _require_flag(cfg, "timeline_view")
    from novel_gen.pipeline.book_facts import BookFacts
    rows = BookFacts(store, cfg).violation_list(at_ch=at_ch)
    if severity:
        want = {s.strip() for s in str(severity).split(",") if s.strip()}
        rows = [r for r in rows if str(r.get("severity")) in want]
    if rule:
        rows = [r for r in rows if str(r.get("rule")) == rule]
    rows = rows[:max(1, min(int(limit or 50), 500))]
    return {"violations": rows, "count": len(rows)}


def _facts_cfg(store):
    """读取项目配置并合并后台全局开关（读不到按未开启处理：查询接口一律 404）。

    REQ-R21/R22 的四个查询接口与生成链路共用同一份开关口径：后台 `sys_config` 是
    唯一权威源。此前这里只读项目快照，导致后台把 `timeline_view` 打开后，老项目
    （快照里没有新字段）的面板仍被判为「未启用」。
    """
    try:
        cfg = store.load_config()
    except Exception:
        logger.exception("项目配置读取失败（M1 查询接口按未开启处理）")
        return None
    try:
        apply_global_overrides(cfg)
    except Exception:
        # 覆盖注入失败不放大成 404：按项目快照判定，留痕可查（§11.6）
        logger.exception("全局开关覆盖注入失败（按项目快照判定）")
    return cfg


def _require_flag(cfg, name: str) -> None:
    if not bool(getattr(cfg, name, False)):
        raise HTTPException(status_code=404, detail=f"开关 {name} 未开启（M1 能力未启用）")
