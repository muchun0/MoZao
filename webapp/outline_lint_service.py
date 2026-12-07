# -*- coding: utf-8 -*-
"""R38 大纲模板/节奏/校验编排服务。

职责：
- 按项目开关门控（模板与节奏走 outline_genre_templates，校验走 outline_lint）；
- 节奏视图只读计算：复用 `agents/pacing.py` 的 plan_outline/key_nodes/volume_pacing/emotion_curve，
  不新增状态文件、不重写节奏算法；
- 校验结果原子落 `projects/{id}/outline_lint.json`，绑定 outline_version；
- ignore 只记录忽略原因；apply 只往 outline_candidates.json 追加候选，绝不覆盖当前大纲。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from fastapi import HTTPException

from novel_gen.pipeline import outline_genre, outline_lint
from novel_gen.pipeline.agents.pacing import PacingAgent, _map_emotion
from novel_gen.pipeline.editor import EditorReview
from novel_gen.store.versioned import _project_lock

from .config_overrides import apply_global_overrides
from .logger import get_logger

logger = get_logger("outline_lint_service")

LINT_FILE = "outline_lint.json"
_RESULT_VERSION = 1
_MAX_PACING_RANGE = 200
_IGNORE_REASON_MAX = 500


def feature_on(store, key: str) -> bool:
    """项目级开关（含后台全局覆盖）；读取失败按关闭处理。"""
    cfg = store.load_config()
    try:
        apply_global_overrides(cfg)
    except Exception:
        logger.exception("读取全局开关失败，按项目配置判断 %s", key)
    return bool(getattr(cfg, key, False))


def _require_switch(store, key: str) -> None:
    if not feature_on(store, key):
        raise HTTPException(status_code=404, detail="功能未开启")


def outline_version(outline: Any) -> str:
    """大纲内容签名：内容变 → 版本变，旧校验结果自动过期。"""
    payload = outline.to_dict() if hasattr(outline, "to_dict") else (outline or {})
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _lint_path(store):
    return store.dir / LINT_FILE


def _load_result(store) -> dict | None:
    data = store._read_json(_lint_path(store), None)
    return data if isinstance(data, dict) else None


def _save_result(store, data: dict) -> None:
    store._write_json(_lint_path(store), data)


def _pipeline_for(store):
    """惰性开管线（延迟 import，避免服务模块加载即触碰 DB/LLM 配置）。"""
    from .core_project import _open_pipeline
    return _open_pipeline(store)


def _default_llm(store):
    """惰性开管线取 LLM；模型配置不可用返回 None（校验降级为纯规则）。"""
    try:
        return _pipeline_for(store).llm
    except Exception:
        logger.exception("大纲校验获取模型失败，降级为纯规则校验")
        return None


# ---------- 模板 ----------

def templates_payload(store) -> dict:
    cfg = store.load_config()
    genre = str(getattr(cfg, "genre", "") or "")
    templates = outline_genre.list_templates(genre)
    recommended = next((t["id"] for t in templates if t.get("recommended")),
                       templates[0]["id"] if templates else "")
    return {
        "templates": templates,
        "recommended": recommended,
        "function_enum": list(outline_genre.function_enum()),
        "genre": genre,
        # 让前端一次拿到校验开关状态，关闭时直接隐藏问题列表入口
        "lint_enabled": feature_on(store, "outline_lint"),
    }


# ---------- 节奏视图（只读计算） ----------

def _chapter_intensity(outline: Any) -> dict[int, int]:
    """章节 → 情绪强度：取覆盖该章的 emotion_curve beat 强度，缺省 3。"""
    lookup: dict[int, int] = {}
    for beat in getattr(outline, "emotion_curve", None) or []:
        try:
            start = int(getattr(beat, "ch_from", 0) or 0)
            end = int(getattr(beat, "ch_to", 0) or 0)
            intensity = int(getattr(beat, "intensity", 3) or 3)
        except (TypeError, ValueError):
            continue
        if start <= 0 or end < start:
            continue
        for no in range(start, end + 1):
            lookup[no] = intensity
    return lookup


def _foreshadow_counts(world: Any) -> tuple[dict[int, int], dict[int, int]]:
    planted: dict[int, int] = {}
    revealed: dict[int, int] = {}
    for item in getattr(world, "foreshadowing", None) or []:
        try:
            buried = int(getattr(item, "buried_ch", 0) or 0)
            reveal = int(getattr(item, "reveal_ch", 0) or 0)
        except (TypeError, ValueError):
            continue
        if buried > 0:
            planted[buried] = planted.get(buried, 0) + 1
        if reveal > 0:
            revealed[reveal] = revealed.get(reveal, 0) + 1
    return planted, revealed


def _pacing_gaps(chapters: list[dict]) -> list[dict]:
    """连续 ≥2 章没有爽点 → 标红区间（REQ 示例：第 8–12 章没有爽点）。"""
    gaps: list[dict] = []
    start = None
    for idx, item in enumerate(chapters):
        no_payoff = int(item.get("payoff_score") or 0) <= 0
        if no_payoff and start is None:
            start = idx
        if not no_payoff and start is not None:
            if idx - start >= 2:
                gaps.append({
                    "from": chapters[start]["no"], "to": chapters[idx - 1]["no"],
                    "reason": f"第 {chapters[start]['no']}–{chapters[idx - 1]['no']} 章连续没有爽点",
                })
            start = None
    if start is not None and len(chapters) - start >= 2:
        gaps.append({
            "from": chapters[start]["no"], "to": chapters[-1]["no"],
            "reason": f"第 {chapters[start]['no']}–{chapters[-1]['no']} 章连续没有爽点",
        })
    return gaps


def pacing_payload(store, from_ch: int = 0, to_ch: int = 0) -> dict:
    """节奏视图数据：读时计算，不落盘。

    老项目没有 key_nodes/volume_pacing/emotion_curve 时按 pacing.plan_outline 幂等补齐
    （零 LLM）；补齐失败返回 has_pacing=False，不抛错。
    """
    outline = store.load_outline()
    chapters = list(getattr(outline, "chapters", None) or []) if outline else []
    if not chapters:
        return {
            "from_ch": 0, "to_ch": 0, "chapters": [], "key_nodes": [],
            "volumes": [], "gaps": [], "has_pacing": False,
            "note": "还没有大纲章节",
        }
    total = len(chapters)
    try:
        start = max(1, int(from_ch or 1))
        end = min(total, int(to_ch or total))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="from_ch / to_ch 必须是正整数")
    if end < start:
        raise HTTPException(status_code=400, detail="to_ch 不能小于 from_ch")
    if end - start + 1 > _MAX_PACING_RANGE:
        raise HTTPException(
            status_code=400,
            detail=f"单次节奏视图最多 {_MAX_PACING_RANGE} 章，请缩小 from_ch–to_ch 区间")

    warning = ""
    try:
        # 只补缺失、零 LLM；不保存（可视化不落盘原则）
        PacingAgent(store.load_config(), None, store).plan_outline(outline)
    except Exception as exc:  # noqa: BLE001 — 节奏补齐失败必须降级，不阻塞视图
        warning = "节奏数据补齐失败，已按最小字段展示"
        logger.exception("节奏数据补齐失败（降级）: %s", exc)

    has_pacing = bool(
        getattr(outline, "key_nodes", None)
        or getattr(outline, "volume_pacing", None)
        or getattr(outline, "emotion_curve", None)
    )
    intensity_map = _chapter_intensity(outline)
    world = None
    try:
        world = store.load_world()
    except Exception:
        logger.exception("节奏视图读取世界观失败（伏笔标记降级为 0）")
    planted, revealed = _foreshadow_counts(world)

    items: list[dict] = []
    for chapter in sorted(chapters, key=lambda c: int(getattr(c, "no", 0) or 0)):
        no = int(getattr(chapter, "no", 0) or 0)
        if no < start or no > end:
            continue
        emotion = str(getattr(chapter, "emotion", "") or "")
        tag = str(getattr(chapter, "tag", "") or "")
        emotion_type = _map_emotion(emotion, tag)
        intensity = int(intensity_map.get(no, 3) or 3)
        payoff = intensity if emotion_type in ("爽点", "笑点") else 0
        hook_text = f"{tag} {emotion}"
        items.append({
            "no": no,
            "title": str(getattr(chapter, "title", "") or ""),
            "volume_no": int(getattr(chapter, "volume_no", 0) or 0),
            "emotion": emotion_type,
            "intensity": intensity,
            "payoff_score": payoff,
            "hook": bool(str(getattr(chapter, "cliffhanger", "") or "").strip())
                    or any(k in hook_text for k in ("钩", "悬念")),
            "foreshadow": {
                "planted": int(planted.get(no, 0)),
                "revealed": int(revealed.get(no, 0)),
            },
        })

    key_nodes = [
        {
            "kind": str(getattr(node, "kind", "") or ""),
            "chapter_no": int(getattr(node, "chapter_no", 0) or 0),
            "description": str(getattr(node, "description", "") or ""),
        }
        for node in (getattr(outline, "key_nodes", None) or [])
        if start <= int(getattr(node, "chapter_no", 0) or 0) <= end
    ]
    volumes = [
        {
            "volume_no": int(getattr(v, "volume_no", 0) or 0),
            "payoff_density": str(getattr(v, "payoff_density", "") or ""),
            "climax_ch": int(getattr(v, "climax_ch", 0) or 0),
            "transition_range": str(getattr(v, "transition_range", "") or ""),
        }
        for v in (getattr(outline, "volume_pacing", None) or [])
    ]
    return {
        "from_ch": start,
        "to_ch": end,
        "chapters": items,
        "key_nodes": key_nodes,
        "volumes": volumes,
        "gaps": _pacing_gaps(items),
        "has_pacing": has_pacing,
        "warning": warning,
    }


# ---------- 校验 ----------

def _attach_ignored(issues: list[dict], ignored: dict[str, dict]) -> None:
    for issue in issues:
        item = ignored.get(issue.get("iid", ""))
        if item:
            issue["ignored"] = True
            issue["ignore_reason"] = str(item.get("reason") or "")


def _public(data: dict, cached: bool) -> dict:
    issues = list(data.get("issues") or [])
    return {
        "outline_version": data.get("outline_version", ""),
        "generated_at": data.get("generated_at", 0),
        "cached": cached,
        "semantic_reviewed": bool(data.get("semantic_reviewed")),
        "semantic_skipped": bool(data.get("semantic_skipped")),
        "semantic_error": str(data.get("semantic_error") or ""),
        "issues": issues,
        "total": len(issues),
    }


def run_lint(store, llm=None, force: bool = False) -> dict:
    """执行/复用校验：同 outline_version 直接读缓存（并发串行），最多一次模型审读。"""
    outline = store.load_outline()
    if not outline or not getattr(outline, "chapters", None):
        raise HTTPException(status_code=400, detail="还没有大纲，无法校验")
    version = outline_version(outline)
    with _project_lock(store.dir):
        cached = _load_result(store)
        if (not force and cached and cached.get("outline_version") == version
                and cached.get("semantic_ok")):
            _attach_ignored(list(cached.get("issues") or []), cached.get("ignored") or {})
            return _public(cached, cached=True)

        if llm is None:
            llm = _default_llm(store)
        try:
            world = store.load_world()
        except Exception:
            logger.exception("校验读取世界观失败（伏笔规则降级为空）")
            world = None
        result = outline_lint.collect_issues(
            outline, world, llm=llm, allow_semantic=llm is not None)

        ignored = dict((cached or {}).get("ignored") or {})
        current_ids = {i.get("iid") for i in result["issues"]}
        # 只保留当前仍存在的问题；已修正的问题不占位，未来重现时重新提示
        ignored = {k: v for k, v in ignored.items() if k in current_ids}
        _attach_ignored(result["issues"], ignored)
        semantic_ok = bool(result["semantic_reviewed"] or result["semantic_skipped"])
        data = {
            "version": _RESULT_VERSION,
            "outline_version": version,
            "generated_at": int(time.time()),
            "semantic_ok": semantic_ok,
            **result,
            "ignored": ignored,
        }
        _save_result(store, data)
        return _public(data, cached=False)


def _require_fresh_result(store, outline) -> dict:
    data = _load_result(store)
    if not data:
        raise HTTPException(status_code=404, detail="还没有校验结果，请先执行校验")
    if data.get("outline_version") != outline_version(outline):
        raise HTTPException(status_code=409, detail="校验结果已过期（大纲已变更），请重新校验")
    return data


def ignore_issue(store, iid: str, reason: str) -> dict:
    """标记忽略并记录原因（≤500 字）；结果过期或 iid 不存在时显式拒绝。"""
    reason = str(reason or "").strip()
    if len(reason) > _IGNORE_REASON_MAX:
        raise HTTPException(status_code=400, detail=f"忽略原因不能超过 {_IGNORE_REASON_MAX} 字")
    outline = store.load_outline()
    if not outline:
        raise HTTPException(status_code=400, detail="还没有大纲")
    with _project_lock(store.dir):
        data = _require_fresh_result(store, outline)
        issues = list(data.get("issues") or [])
        issue = next((i for i in issues if i.get("iid") == iid), None)
        if issue is None:
            raise HTTPException(status_code=404, detail="该问题不存在或已被修正")
        ignored = dict(data.get("ignored") or {})
        ignored[iid] = {"reason": reason, "ts": int(time.time())}
        issue["ignored"] = True
        issue["ignore_reason"] = reason
        data["issues"] = issues
        data["ignored"] = ignored
        _save_result(store, data)
    return {"ignored": True, "iid": iid, "reason": reason}


def apply_issue(store, iid: str) -> dict:
    """按建议生成候选大纲：只追加 outline_candidates.json，不覆盖当前 HEAD。"""
    outline = store.load_outline()
    if not outline:
        raise HTTPException(status_code=400, detail="还没有大纲")
    with _project_lock(store.dir):
        data = _require_fresh_result(store, outline)
        issue = next((i for i in (data.get("issues") or []) if i.get("iid") == iid), None)
        if issue is None:
            raise HTTPException(status_code=404, detail="该问题不存在或已被修正")
        action = str(issue.get("suggestion") or issue.get("message") or "").strip()
        review = EditorReview(
            passed=False, score=5,
            issues=[str(issue.get("message") or "")],
            suggestions=[str(issue.get("suggestion") or "")],
            priority_actions=[action] if action else [],
        )
        try:
            pipeline = _pipeline_for(store)
            research = store.load_research()
            research_block = research.to_prompt_block() if research else ""
            candidates = pipeline.editor.revise_candidates(
                pipeline.cfg, outline, review, research_block, n=1)
        except Exception as exc:  # noqa: BLE001 — 用户显式操作失败必须报错
            logger.exception("大纲问题候选生成失败: %s", exc)
            raise HTTPException(status_code=502, detail="候选生成失败，请检查模型配置后重试") from exc
        if not candidates:
            raise HTTPException(status_code=502, detail="模型未返回可用候选，请稍后重试")
        existing = store.load_outline_candidates()
        merged = existing + [c.to_dict() for c in candidates]
        store.save_outline_candidates(merged)
        return {
            "applied": False,
            "candidate_index": len(existing),
            "candidates": len(merged),
            "message": "已生成候选，请在大纲候选区选择采用（当前大纲未改动）",
        }
