# -*- coding: utf-8 -*-
"""全书体检路由（R2）：只读接口，全部收敛到 novel_gen.pipeline.consistency_report。

约束：不触发重写、不写库、不落盘；所有接口统一用户身份校验 + 项目权限校验。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from ..logger import get_logger
from fastapi import Body, Query
from novel_gen.pipeline import consistency_alerts as alerts
from novel_gen.pipeline import consistency_report as report
from novel_gen.pipeline import artifact_staleness as staleness

logger = get_logger(__name__)


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(value)))


def _open_store(project_id: str, user: dict):
    _check_project_access(project_id, user)
    return _find_project(project_id)


def _cfg(store):
    """项目配置 + 后台全局开关（读接口同样以后台开关为唯一权威源）。"""
    from ..config_overrides import apply_global_overrides
    cfg = store.load_config()
    try:
        apply_global_overrides(cfg)
    except Exception:
        # 后台开关读不到时按项目配置继续，但必须留痕（降级必留痕）
        logger.warning("全局开关覆盖失败（按项目配置继续）: project=%s",
                       getattr(store, "dir", ""), exc_info=True)
    return cfg


def _require_flag(cfg, name: str, label: str) -> None:
    """开关关闭时新增接口一律 404（REQ-R40 可关可退）。"""
    if not bool(getattr(cfg, name, False)):
        raise HTTPException(status_code=404, detail=f"{label}未开启")


def _chapter_from_aid(aid: str) -> int:
    """aid 形如 `{ch}-{hash}`；解析失败按非法请求返回 400。"""
    head = str(aid or "").split("-", 1)[0]
    if not head.isdigit() or int(head) <= 0:
        raise HTTPException(status_code=400, detail="告警 id 非法")
    return int(head)


def _stale_set(flags: dict) -> set[int]:
    return {int(n) for n in (flags.get("stale_chapters") or [])}


def _mark_conflicts(items: list, stale_set: set[int]) -> None:
    """冲突条目所属章节的记录过期时打标；只加字段，不改判定结论。"""
    for item in items or []:
        try:
            chapter = int(item.get("chapter") or 0)
        except (TypeError, ValueError):
            chapter = 0
        item["record_stale"] = chapter in stale_set


def _mark_foreshadow(items: list, stale_set: set[int]) -> None:
    """伏笔条目的埋设/回收章命中过期章时打标（字段非法时该条按「未过期」降级）。"""
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            chs = {int(item.get("buried_ch") or 0), int(item.get("reveal_ch") or 0)}
        except (TypeError, ValueError):
            chs = set()
        item["record_stale"] = bool(chs & stale_set)


def _mark_coverage(rows: list, flags: dict) -> None:
    """覆盖视图逐行补「该视图有哪些章已过期」，供前端精确标注。"""
    by_view = flags.get("stale_by_view") or {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        row["stale_chapters"] = list(by_view.get(row.get("view"), []))


def _attach_staleness(data: dict, flags: dict) -> dict:
    """把标脏结果挂到体检响应，并给受影响的条目打「记录可能过期」标记。

    只在路由层做标注：不改 consistency_report 的既有冲突判定（R11 并行改动面）。
    覆盖视图有两种响应结构：overview 嵌在 `coverage.views`，独立 coverage 接口在顶层 `views`。
    """
    data["staleness"] = flags
    stale_set = _stale_set(flags)
    _mark_conflicts((data.get("conflicts") or {}).get("items"), stale_set)
    _mark_foreshadow((data.get("foreshadow") or {}).get("items"), stale_set)
    _mark_coverage((data.get("coverage") or {}).get("views"), flags)
    _mark_coverage(data.get("views"), flags)
    return data


@app.get("/api/projects/{project_id}/consistency/overview")
def consistency_overview(project_id: str, user: dict = Depends(_require_user)):
    """全书体检首屏：账本覆盖计数 / 伏笔状态计数 / 一致性冲突计数 + 各分类前 N 条。"""
    store = _open_store(project_id, user)
    data = report.build_overview(store, store.load_config())
    return _attach_staleness(data, staleness.analyze(store))


@app.get("/api/projects/{project_id}/consistency/coverage")
def consistency_coverage(project_id: str, up_to: int = 0,
                         user: dict = Depends(_require_user)):
    """账本覆盖明细（分页无需：视图数量固定）；up_to=0 表示以当前已写最大章为基准。"""
    store = _open_store(project_id, user)
    data = report.build_coverage(store, up_to_chapter=(up_to or None))
    return _attach_staleness(data, staleness.analyze(store))


@app.get("/api/projects/{project_id}/consistency/foreshadow")
def consistency_foreshadow(project_id: str, state: str = "",
                           limit: int = 50, offset: int = 0,
                           user: dict = Depends(_require_user)):
    """伏笔台账（可按状态筛选：overdue/stalled/due_soon/planted/revealed）。"""
    store = _open_store(project_id, user)
    items = report.build_foreshadow(store, store.load_config())
    flags = staleness.analyze(store)
    _mark_foreshadow(items, _stale_set(flags))
    if state:
        items = [i for i in items if i["state"] == state]
    total = len(items)
    offset = _clamp(offset, 0, total)
    return {"items": items[offset: offset + _clamp(limit, 1, 200)],
            "total": total, "offset": offset, "staleness": flags}


@app.get("/api/projects/{project_id}/consistency/conflicts")
def consistency_conflicts(project_id: str, severity: str = "",
                          limit: int = 50, offset: int = 0,
                          user: dict = Depends(_require_user)):
    """一致性冲突清单（全书校验 + 章节质检），按严重度排序。

    额外下发 sources（计数口径）：全书校验 / 单章质检各多少条、合并去重后多少条，
    让前端能解释「工具 21 条、体检 36 条」这类差异，而不是再给第四套数字。
    """
    store = _open_store(project_id, user)
    # R11：计数口径（全书/单章/合并去重），让前端能解释条数差异
    items, sources = report.build_conflicts_with_counts(store)
    total = len(items)
    # R13：给受影响章的冲突条目打「记录可能过期」标记
    flags = staleness.analyze(store)
    _mark_conflicts(items, _stale_set(flags))
    if severity:
        items = [i for i in items if i["severity"] == severity]
    page_total = len(items)
    offset = _clamp(offset, 0, page_total)
    return {"items": items[offset: offset + _clamp(limit, 1, 200)],
            "total": page_total, "merged_total": total,
            "sources": sources, "offset": offset, "staleness": flags}


@app.get("/api/projects/{project_id}/consistency/entities")
def consistency_entities(project_id: str, q: str = "", kind: str = "",
                         limit: int = 50, offset: int = 0,
                         user: dict = Depends(_require_user)):
    """人物/设定提及索引：每个实体的出现章节与次数（流式扫描，不载入全书）。"""
    store = _open_store(project_id, user)
    return report.build_entity_index(store, query=q, kind=kind,
                                     limit=_clamp(limit, 1, 200), offset=_clamp(offset, 0, 10_000))


@app.get("/api/projects/{project_id}/consistency/mentions")
def consistency_mentions(project_id: str, name: str,
                         alias: list[str] = Query(default=[]),
                         limit_chapters: int = 50,
                         user: dict = Depends(_require_user)):
    """单个实体的章节内定位：每章命中次数 + 原文片段 + 字符偏移。"""
    store = _open_store(project_id, user)
    if not (name or "").strip():
        raise HTTPException(status_code=400, detail="name 不能为空")
    return report.search_mentions(store, name, alias,
                                  limit_chapters=_clamp(limit_chapters, 1, 200))


# ---------------- R40 写作期一致性告警（只读投影 + 两个轻写接口） ----------------

@app.get("/api/projects/{project_id}/consistency/alerts")
def consistency_alerts(project_id: str, ch: int, include_minor: bool = False,
                       limit: int = 50, user: dict = Depends(_require_user)):
    """本章相关告警（默认只出 fatal/major）；账本异常按 kind 降级，不整页失败。"""
    store = _open_store(project_id, user)
    cfg = _cfg(store)
    _require_flag(cfg, "consistency_alert_panel", "一致性告警")
    if int(ch) <= 0:
        raise HTTPException(status_code=400, detail="ch 必须是正整数")
    return alerts.build_alerts(store, int(ch), cfg, include_minor=bool(include_minor),
                               limit=_clamp(limit, 1, alerts.MAX_ALERTS))


@app.get("/api/projects/{project_id}/consistency/alerts/{aid}/evidence")
def consistency_alert_evidence(project_id: str, aid: str,
                               user: dict = Depends(_require_user)):
    """双端证据：本章位置 + 对照章原文（并排查看/跳转高亮）。"""
    store = _open_store(project_id, user)
    cfg = _cfg(store)
    _require_flag(cfg, "consistency_alert_panel", "一致性告警")
    chapter_no = _chapter_from_aid(aid)
    data = alerts.build_alerts(store, chapter_no, cfg,
                               include_minor=True, include_ignored=True)
    item = next((x for x in data["items"] if x.get("aid") == aid), None)
    if item is None:
        raise HTTPException(status_code=404, detail="告警不存在或已失效")
    return {"item": item, "span": item.get("span"),
            "evidence": item.get("evidence") or [], "ch": chapter_no}


@app.post("/api/projects/{project_id}/consistency/alerts/{aid}/ignore")
def consistency_alert_ignore(project_id: str, aid: str, payload: dict = Body(default={}),
                             user: dict = Depends(_require_user)):
    """误报标记（按 aid 幂等）：记录原因，复检不再提示；只记不学习。"""
    store = _open_store(project_id, user)
    cfg = _cfg(store)
    _require_flag(cfg, "consistency_alert_panel", "一致性告警")
    chapter_no = _chapter_from_aid(aid)
    data = alerts.build_alerts(store, chapter_no, cfg,
                               include_minor=True, include_ignored=True)
    item = next((x for x in data["items"] if x.get("aid") == aid), None)
    if item is None:
        raise HTTPException(status_code=404, detail="告警不存在或已失效")
    entry = alerts.record_ignored(
        store, aid=aid, aid_hash_=item.get("aid_hash", ""), kind=item.get("kind", ""),
        chapter_no=chapter_no, reason=str((payload or {}).get("reason") or ""))
    return {"item": entry, "ignored": True, "ignored_count":
            sum(1 for x in alerts.load_ignored(store) if int(x.get("ch") or 0) == chapter_no)}


@app.post("/api/projects/{project_id}/consistency/impact")
def consistency_impact(project_id: str, payload: dict = Body(...),
                       user: dict = Depends(_require_user)):
    """改设定的影响面：与章节 stale 判定同源，返回 regenerate_from 供既有门禁重写。"""
    store = _open_store(project_id, user)
    cfg = _cfg(store)
    _require_flag(cfg, "consistency_alert_panel", "一致性告警")
    entity = str((payload or {}).get("entity") or "").strip()
    if not entity:
        raise HTTPException(status_code=400, detail="entity 不能为空")
    try:
        return alerts.build_impact(
            store, entity, change=str((payload or {}).get("change") or ""),
            from_ch=int((payload or {}).get("from_ch") or 0), cfg=cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/projects/{project_id}/chapters/{no}/memory-preview")
def chapter_memory_preview(project_id: str, no: int, entity: str = "",
                           user: dict = Depends(_require_user)):
    """只读记忆装配预览（不进生成链路、不计费）；可按 entity 定位注入块。"""
    store = _open_store(project_id, user)
    cfg = _cfg(store)
    _require_flag(cfg, "memory_preview", "记忆装配预览")
    if int(no) <= 0:
        raise HTTPException(status_code=400, detail="章号必须是正整数")
    return alerts.build_memory_preview(store, int(no), cfg, entity=entity)


@app.post("/api/projects/{project_id}/chapters/{no}/rejected")
def chapter_rejected(project_id: str, no: int, payload: dict = Body(...),
                     user: dict = Depends(_require_user)):
    """记录批注拒绝：与 R36 共用 rejected.json 唯一写入口，scope=consistency。"""
    store = _open_store(project_id, user)
    cfg = _cfg(store)
    _require_flag(cfg, "consistency_alert_panel", "一致性告警")
    original = str((payload or {}).get("original") or "").strip()
    if int(no) <= 0 or not original:
        raise HTTPException(status_code=400, detail="章号与 original 不能为空")
    entry = alerts.record_consistency_rejection(
        store, chapter_no=int(no), original=original,
        kind=str((payload or {}).get("kind") or ""),
        reason=str((payload or {}).get("reason") or ""))
    if not entry:
        raise HTTPException(status_code=400, detail="original 规范化后为空，无法记录")
    return {"item": entry}
