# -*- coding: utf-8 -*-
"""R36 分层润色编排服务（路由 → 本层 → novel_gen/pipeline/polish）。

边界：
- 只做编排、开关校验、计费、并发锁与异常映射，不放 SQL、不写正文副本；
- 正文写入统一走 `novel_gen.store.inline_edit.apply_inline_text`（一个版本）；
- 规则/报告为纯确定性，零 LLM；L1/L2/L3 与压缩/扩写各一次模型调用。
"""
from __future__ import annotations

import logging
import re
import time
from collections import Counter

from novel_gen.llm.json_parse import parse_json_obj
from novel_gen.pipeline.polish import constants as C
from novel_gen.pipeline.polish.rules import build_report, count_info_points, scan_rules
from novel_gen.pipeline.polish.session import (
    PolishConflict,
    PolishError,
    PolishNotFound,
    accept_item,
    apply_session,
    assign_iids,
    build_draft,
    chapter_lock,
    clear_active,
    is_rejected,
    list_sessions,
    load_active,
    load_session,
    make_session_id,
    next_session_index,
    parse_session_id,
    reject_item,
    save_session,
    session_path,
    set_active,
)
from novel_gen.pipeline.polish.tiers import classify_change, load_polish_prompt
from novel_gen.pipeline.quality.text_tools import norm_sentence
from novel_gen.store.inline_edit import content_hash, current_version, normalize_text
from novel_gen.store.wordcount import count_words

from .config_overrides import apply_global_overrides
from .core_project import _open_pipeline
from .core_settle import _settle_billing_mode
from .logger import get_logger
from .settle_ledger import content_digest, settle_product

logger = get_logger("polish")

_KIND_BY_TIER = {"L1": "correction", "L2": "expression", "L3": "style"}
_MAX_MODEL_ITEMS = 40


# ---------- 开关 ----------
def project_cfg(store):
    """读取项目配置并合并后台全局覆盖（失败降级为项目配置，仅留痕）。"""
    cfg = store.load_config()
    try:
        apply_global_overrides(cfg)
    except Exception:
        logger.warning("润色读取全局开关覆盖失败（使用项目配置）", exc_info=True)
    return cfg


def is_enabled(store) -> bool:
    return bool(getattr(project_cfg(store), "polish_tiers", False))


def ensure_enabled(store) -> None:
    """开关关闭时新接口一律 404（关闭态行为与当前版本逐字一致）。"""
    if not is_enabled(store):
        raise PolishNotFound("分层润色未开启", code="POLISH_DISABLED", status_code=404)


def _rule_check_on(store) -> bool:
    return bool(getattr(project_cfg(store), "polish_rule_check", True))


# ---------- 通用 ----------
def _chapter(store, no: int):
    ch = store.load_chapter(int(no))
    if ch is None:
        raise PolishNotFound(f"章节 {no} 未生成")
    return ch


def _norm_scope(scope, length: int) -> tuple[int, int, dict]:
    """把前端 scope（可省略）归一为 [start, end) 与回显结构。"""
    if not scope or str(scope.get("type") or "") != "span":
        return 0, length, {"type": "chapter", "start": 0, "end": length}
    try:
        start = max(0, min(int(scope.get("start") or 0), length))
        end = max(start, min(int(scope.get("end") or length), length))
    except (TypeError, ValueError):
        raise PolishError("选区参数非法", code="BAD_SCOPE", status_code=400)
    if end <= start:
        raise PolishError("选区为空", code="BAD_SCOPE", status_code=400)
    return start, end, {"type": "span", "start": start, "end": end}


def _reject_filtered(store, chapter_no: int, items: list[dict]) -> list[dict]:
    """过滤已被退回的改法（同章 + 规范化片段 + 类型）。"""
    out = []
    for it in items:
        if is_rejected(store, chapter_no, it.get("original") or "", it.get("kind") or "expression"):
            continue
        out.append(it)
    return out


def _dedupe_items(items: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out = []
    for it in items:
        key = (tuple(it.get("span") or []), it.get("suggested"), it.get("kind"))
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def _settle_generation(store, session_id: str, generated_text: str) -> dict:
    """按模型实际生成字数结算（规则层/接受退回不产生调用，不计费）。"""
    words = count_words("chapter", {"content": generated_text or ""})
    if words <= 0:
        return {"charged": 0.0, "words": 0, "mode": ""}
    try:
        mode = _settle_billing_mode(store)
        settled = settle_product(store, "polish", session_id, words, mode=mode,
                                 project_id=store.dir.name,
                                 content_sha=content_digest(generated_text or ""))
    except Exception:
        logger.exception("润色计费失败: project=%s session=%s", store.dir.name, session_id)
        raise PolishError("润色计费失败，请重试", code="SETTLE_FAILED", status_code=500)
    if not settled:
        raise PolishError("润色计费失败，请重试", code="SETTLE_FAILED", status_code=500)
    return {"charged": float(settled.get("charged") or 0.0), "words": words, "mode": mode}


def _resolve_llm(store, llm):
    return llm if llm is not None else _open_pipeline(store).llm


def _discard_session(store, session_id: str) -> None:
    """计费失败时回滚刚落的会话基线，避免「收费无产物」。"""
    try:
        ch, k = parse_session_id(session_id)
        session_path(store, ch, k).unlink(missing_ok=True)
    except Exception:
        logger.warning("回滚润色会话文件失败: %s", session_id, exc_info=True)


def _persist_then_charge(store, chapter_no: int, raw: dict, generated: str) -> dict:
    """先落会话基线再计费；计费失败回滚会话，计费成功补记账。

    遵循资金红线「先落基线再扣费」；补记账失败只会漏扣，不会重扣。
    """
    raw.update({"generated_words": 0, "charged": 0.0})
    save_session(store, raw)
    set_active(store, chapter_no, str(raw["session_id"]))
    try:
        billing = _settle_generation(store, raw["session_id"], generated)
    except Exception:
        _discard_session(store, raw["session_id"])
        clear_active(store, chapter_no)
        raise
    raw.update({"generated_words": billing["words"], "charged": billing["charged"]})
    try:
        save_session(store, raw)
    except Exception:
        logger.warning("润色补记账落盘失败（漏扣不重扣）: %s", raw["session_id"], exc_info=True)
    return raw


def _call_llm(llm, system: str, user: str) -> dict:
    """一次模型调用 + 容错 JSON 解析；异常向上抛由编排层降级。"""
    raw = llm.chat(system, user, temperature=0.4, max_tokens=2000, json_mode=True)
    data = parse_json_obj(raw)
    return data if isinstance(data, dict) else {}


def _locate(text: str, fragment: str) -> int:
    """在给定文本中定位模型返回的原文片段；找不到返回 -1。"""
    frag = (fragment or "").strip()
    if not frag or "\n" in frag:
        return -1
    idx = text.find(frag)
    if idx >= 0:
        return idx
    # 模型可能带首尾标点，退化用去标点后的归一化片段再找一次
    norm_frag = norm_sentence(frag)
    if len(norm_frag) < 4:
        return -1
    for pos in range(0, max(0, len(text) - len(norm_frag) + 1)):
        if norm_sentence(text[pos:pos + len(norm_frag) + 2]).startswith(norm_frag):
            return pos
    return -1


def _model_items(store, chapter_no: int, tier: str, scope_text: str, offset: int,
                 instruction: str, llm) -> tuple[list[dict], str, bool]:
    """调用模型生成建议并定位区间；返回 (items, generated_text, degraded)。"""
    kind = _KIND_BY_TIER[tier]
    system = load_polish_prompt(tier.lower()) or (
        "你是中文小说润色编辑，只输出 JSON：{\"items\":[{\"original\":\"\","
        "\"suggested\":\"\",\"reason\":\"\"}]}")
    user = (f"【润色要求】{instruction or '按档位要求润色'}\n"
            f"【正文】\n{scope_text}\n\n请输出 JSON。")
    try:
        data = _call_llm(llm, system, user)
    except Exception:
        logger.warning("润色模型调用失败（降级为规则层）: project=%s ch=%s tier=%s",
                       store.dir.name, chapter_no, tier, exc_info=True)
        return [], "", True
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        logger.warning("润色模型输出无 items（降级为规则层）: project=%s ch=%s tier=%s",
                       store.dir.name, chapter_no, tier)
        return [], "", True

    items: list[dict] = []
    generated: list[str] = []
    for raw in raw_items[:_MAX_MODEL_ITEMS]:
        if not isinstance(raw, dict):
            continue
        original = str(raw.get("original") or "").strip()
        suggested = str(raw.get("suggested") or "").strip()
        if not original or not suggested or original == suggested:
            continue
        idx = _locate(scope_text, original)
        if idx < 0:
            logger.info("润色建议原文未在选区命中，已丢弃: ch=%s original=%s",
                        chapter_no, original[:30])
            continue
        verdict = classify_change(original, suggested, tier)
        items.append({
            "kind": kind,
            "subtype": tier.lower(),
            "span": [offset + idx, offset + idx + len(original)],
            "original": original[:C.MAX_FRAGMENT_CHARS],
            "suggested": suggested[:C.MAX_FRAGMENT_CHARS],
            "reason": str(raw.get("reason") or "")[:C.MAX_FRAGMENT_CHARS],
            "actionable": True,
            "out_of_tier": bool(verdict["out_of_tier"]),
            "tier_note": verdict["reason"],
        })
        generated.append(suggested)
    return items, "".join(generated), False


# ---------- 创建会话 ----------
def create_polish_session(store, chapter_no: int, tier: str, scope=None,
                          instruction: str = "", llm=None) -> dict:
    tier = str(tier or "").upper()
    if tier not in C.TIER_LABELS:
        raise PolishError("润色档位必须是 L1/L2/L3", code="BAD_TIER", status_code=400)
    chapter = _chapter(store, chapter_no)
    content = normalize_text(chapter.content)
    if not content.strip():
        raise PolishError("本章正文为空", code="EMPTY_CHAPTER", status_code=400)
    start, end, scope_view = _norm_scope(scope, len(content))
    scope_text = content[start:end]

    with chapter_lock(store, chapter_no):
        _ensure_no_active(store, chapter_no)
        base_version = current_version(store, chapter_no)
        base_hash = content_hash(content)

        items: list[dict] = []
        if _rule_check_on(store):
            items.extend(scan_rules(content, start, end))
        model_items, generated, degraded = _model_items(
            store, chapter_no, tier, scope_text, start, instruction, _resolve_llm(store, llm))
        items.extend(model_items)
        items = _dedupe_items(_reject_filtered(store, chapter_no, items))
        if not items:
            raise PolishError(
                "未发现可改之处或模型未返回有效建议，可尝试整章润色",
                code="NO_SUGGESTION", status_code=422)

        session_id = make_session_id(chapter_no, next_session_index(store, chapter_no))
        raw = {
            "session_id": session_id,
            "chapter": int(chapter_no),
            "kind": "polish",
            "tier": tier,
            "scope": scope_view,
            "instruction": (instruction or "")[:C.MAX_FRAGMENT_CHARS],
            "base_version": base_version,
            "base_hash": base_hash,
            "items": assign_iids(items),
            "draft_rev": 0,
            "applied_version": None,
            "status": "open",
            "degraded": bool(degraded),
            "created_at": _now(),
        }
        _persist_then_charge(store, chapter_no, raw, generated)
        logger.info("创建润色会话: project=%s ch=%s session=%s tier=%s items=%d words=%d charged=%.2f",
                    store.dir.name, chapter_no, session_id, tier, len(items),
                    raw.get("generated_words", 0), float(raw.get("charged") or 0.0))
        return raw


def _ensure_no_active(store, chapter_no: int) -> None:
    active = load_active(store, chapter_no)
    if not active:
        return
    try:
        session = load_session(store, active)
    except PolishError:
        clear_active(store, chapter_no)
        return
    if session.get("status") == "open":
        raise PolishConflict(
            f"本章已有进行中的润色会话（{active}），请先应用或关闭它",
            code="ACTIVE_SESSION", status_code=409)
    clear_active(store, chapter_no)


# ---------- 压缩 / 扩写（FR-4） ----------
def create_special_session(store, chapter_no: int, *, mode: str, scope=None,
                           target_chars: int = 0, instruction: str = "", llm=None) -> dict:
    if mode not in ("compress", "expand"):
        raise PolishError("未知的定向改写类型", code="BAD_MODE", status_code=400)
    chapter = _chapter(store, chapter_no)
    content = normalize_text(chapter.content)
    start, end, scope_view = _norm_scope(scope, len(content))
    seg = content[start:end]
    if not seg.strip():
        raise PolishError("目标区间为空", code="EMPTY_SCOPE", status_code=400)
    if mode == "compress":
        if int(target_chars or 0) <= 0:
            raise PolishError("请提供压缩目标字数", code="BAD_TARGET", status_code=400)
        ask = f"把下面这段压缩到约 {int(target_chars)} 字以内。"
    else:
        ask = (f"把下面这段扩写到约 {int(target_chars)} 字。" if int(target_chars or 0) > 0
               else "给下面这段补充感官细节或心理活动。")

    system = load_polish_prompt(mode) or "只输出 JSON：{\"suggested\":\"\",\"reason\":\"\"}"
    user = f"【要求】{ask}\n{('【补充说明】' + instruction) if instruction else ''}\n【正文】\n{seg}"
    try:
        data = _call_llm(_resolve_llm(store, llm), system, user)
        suggested = str(data.get("suggested") or "").strip()
    except Exception:
        logger.warning("定向%s模型调用失败: project=%s ch=%s",
                       "压缩" if mode == "compress" else "扩写",
                       store.dir.name, chapter_no, exc_info=True)
        raise PolishError("模型调用失败，请重试", code="LLM_FAILED", status_code=500)
    if not suggested or suggested == seg:
        raise PolishError("模型未产出有效结果，请重试", code="NO_RESULT", status_code=422)

    with chapter_lock(store, chapter_no):
        _ensure_no_active(store, chapter_no)
        session_id = make_session_id(chapter_no, next_session_index(store, chapter_no))
        item = {
            "kind": mode,
            "subtype": mode,
            "span": [start, end],
            "original": seg[:C.MAX_FRAGMENT_CHARS],
            "suggested": suggested[:C.MAX_FRAGMENT_CHARS],
            "reason": str(data.get("reason") or "")[:C.MAX_FRAGMENT_CHARS],
            "actionable": True,
            "out_of_tier": False,
            "info_points_before": count_info_points(seg),
            "info_points_after": count_info_points(suggested),
        }
        if is_rejected(store, chapter_no, item["original"], mode):
            raise PolishError("该段的同类改法已被退回，不再重复提出",
                              code="ALREADY_REJECTED", status_code=422)
        raw = {
            "session_id": session_id,
            "chapter": int(chapter_no),
            "kind": mode,
            "tier": "C" if mode == "compress" else "E",
            "scope": scope_view,
            "instruction": (instruction or "")[:C.MAX_FRAGMENT_CHARS],
            "base_version": current_version(store, chapter_no),
            "base_hash": content_hash(content),
            "items": assign_iids([item]),
            "draft_rev": 0,
            "applied_version": None,
            "status": "open",
            "degraded": False,
            "created_at": _now(),
        }
        _persist_then_charge(store, chapter_no, raw, suggested)
        return raw


# ---------- 读取 / 核销 ----------
def _counts(items: list[dict]) -> dict:
    c = Counter(str(it.get("status") or "pending") for it in items or [])
    return {k: int(c.get(k, 0)) for k in ("pending", "accepted", "rejected", "ignored")}


def session_view(store, session: dict) -> dict:
    """会话 → 前端视图：附带草稿、过期标记与核销计数。"""
    ch = int(session["chapter"])
    chapter = store.load_chapter(ch)
    stale = chapter is None
    draft = None
    if chapter is not None:
        content = normalize_text(chapter.content)
        stale = (current_version(store, ch) != int(session.get("base_version") or 0)
                 or content_hash(content) != str(session.get("base_hash") or ""))
        if not stale:
            draft = build_draft(content, session.get("items") or [])
    view = dict(session)
    view["draft"] = draft
    view["stale"] = stale
    view["counts"] = _counts(session.get("items") or [])
    return view


def get_session(store, session_id: str) -> dict:
    return session_view(store, load_session(store, session_id))


def accept(store, session_id: str, iid: str) -> dict:
    session = load_session(store, session_id)
    if session.get("status") == "applied":
        raise PolishConflict("会话已应用，不能继续接受", code="SESSION_APPLIED", status_code=409)
    session = accept_item(store, session, iid)
    view = session_view(store, session)
    return {"draft_rev": session.get("draft_rev", 0), "draft": view.get("draft"),
            "counts": view.get("counts"), "stale": view.get("stale")}


def reject(store, session_id: str, iid: str, reason: str = "") -> dict:
    session = load_session(store, session_id)
    session = reject_item(store, session, iid, reason)
    view = session_view(store, session)
    return {"ok": True, "counts": view.get("counts")}


def apply(store, session_id: str) -> dict:
    session = load_session(store, session_id)
    session = apply_session(store, session)
    return {"applied_version": session.get("applied_version"),
            "status": session.get("status"),
            "counts": _counts(session.get("items") or [])}


def rules_check(store, chapter_no: int, scope=None) -> dict:
    chapter = _chapter(store, chapter_no)
    content = normalize_text(chapter.content)
    start, end, _ = _norm_scope(scope, len(content))
    t0 = time.perf_counter()
    items = scan_rules(content, start, end)
    items = _reject_filtered(store, chapter_no, items)
    for idx, it in enumerate(items, start=1):
        it.setdefault("iid", f"rc_{idx:03d}")
    elapsed = int((time.perf_counter() - t0) * 1000)
    return {"items": items, "count": len(items), "elapsed_ms": elapsed}


def ai_report(store, chapter_no: int) -> dict:
    chapter = _chapter(store, chapter_no)
    return build_report(normalize_text(chapter.content))


def ledger(store, chapter_no: int | None = None) -> dict:
    if chapter_no:
        sessions = list_sessions(store, chapter_no)
    else:
        sessions = []
        for folder in sorted((store.dir / "polish").glob("[0-9]*")):
            if folder.is_dir():
                sessions.extend(list_sessions(store, int(folder.name)))
    rows = []
    for s in sessions:
        rows.append({
            "session_id": s.get("session_id"), "chapter": s.get("chapter"),
            "tier": s.get("tier"), "kind": s.get("kind"), "status": s.get("status"),
            "applied_version": s.get("applied_version"),
            "counts": _counts(s.get("items") or []),
            "created_at": s.get("created_at"),
        })
    return {"sessions": rows}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


__all__ = [
    "PolishError", "PolishNotFound", "PolishConflict",
    "is_enabled", "ensure_enabled", "create_polish_session",
    "create_special_session", "get_session", "accept", "reject", "apply",
    "rules_check", "ai_report", "ledger",
]
