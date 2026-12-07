# -*- coding: utf-8 -*-
"""R38 大纲结构校验：确定性规则优先 + 至多一次模型语义审读。

边界（REQ-R38 §7 / TECH-R38 §6）：
- 只看结构与逻辑，不看文字质量；
- 规则命中足以定位（≥3 条）时不调模型；模型失败只返回规则结果并标注「未做语义审读」；
- 每条问题带稳定 iid、章号、字段、修正方向，供前端定位/忽略/生成候选；
- 本模块不写正文、不改大纲；落盘由 webapp 侧服务统一原子写。
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from . import outline_genre

logger = logging.getLogger(__name__)

LEVEL_ERROR = "错误"
LEVEL_WARN = "提醒"
LEVEL_SUGGEST = "建议"

# 规则命中达到此数量即认为「足以定位」，不再消耗一次模型审读
_SEMANTIC_SKIP_THRESHOLD = 3
# 单次语义审读返回的问题上限，避免结果文件膨胀
_SEMANTIC_MAX_ISSUES = 30
# 语义审读最多喂给模型的章节数（超出按等距抽样，控制 token）
_SEMANTIC_MAX_CHAPTERS = 100


def issue_id(kind: str, ch: int, field: str, anchor: str = "") -> str:
    """稳定问题 id：同 kind/章/字段/锚点 → 同 iid，忽略记录才能跨复检记忆。"""
    raw = f"{kind}|{int(ch or 0)}|{field}|{anchor}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _issue(kind: str, ch: int, field: str, message: str, suggestion: str,
           level: str = LEVEL_ERROR, anchor: str = "") -> dict:
    return {
        "iid": issue_id(kind, ch, field, anchor),
        "level": level,
        "kind": kind,
        "ch": int(ch or 0),
        "field": field,
        "message": message,
        "suggestion": suggestion,
        "ignored": False,
    }


def _rule_volume_order(outline: Any) -> list[dict]:
    """分卷时间序：起止章合法、不重叠、按卷号递增。"""
    chapters = list(getattr(outline, "chapters", None) or [])
    total = len(chapters)
    vols = sorted((v for v in (getattr(outline, "volumes", None) or []) if getattr(v, "no", 0)),
                  key=lambda v: int(v.no))
    out: list[dict] = []
    prev_end = 0
    for vol in vols:
        start = int(getattr(vol, "start_ch", 0) or 0)
        end = int(getattr(vol, "end_ch", 0) or 0)
        if start < 1 or end < 1:
            out.append(_issue(
                "volume_order", start, "volumes",
                f"第{vol.no}卷缺少起止章（start_ch={start}, end_ch={end}）",
                "补齐该卷起止章，确保落在全书 1–N 章范围内",
                anchor=str(vol.no)))
            continue
        if start > end:
            out.append(_issue(
                "volume_order", start, "volumes",
                f"第{vol.no}卷起止章倒置（start_ch={start} > end_ch={end}）",
                "把起始章改到结束章之前",
                anchor=str(vol.no)))
        if total and end > total:
            out.append(_issue(
                "volume_order", end, "volumes",
                f"第{vol.no}卷结束章 {end} 超出全书 {total} 章",
                f"把 end_ch 调整到 1–{total}",
                anchor=str(vol.no)))
        if prev_end and start <= prev_end:
            out.append(_issue(
                "volume_order", start, "volumes",
                f"第{vol.no}卷起始章 {start} 与前卷结束章 {prev_end} 重叠",
                "调整卷区间，保证卷与卷之间按时间顺序衔接",
                anchor=str(vol.no)))
        prev_end = max(prev_end, end)
    return out


def _rule_key_nodes(outline: Any) -> list[dict]:
    """关键节点章号必须落在全书范围内。"""
    total = len(list(getattr(outline, "chapters", None) or []))
    out: list[dict] = []
    for node in getattr(outline, "key_nodes", None) or []:
        ch = int(getattr(node, "chapter_no", 0) or 0)
        kind = str(getattr(node, "kind", "") or "")
        if total and (ch < 1 or ch > total):
            out.append(_issue(
                "key_node_range", ch, "key_nodes",
                f"关键节点「{kind}」落在第 {ch} 章，超出全书 {total} 章",
                f"把该节点调整到 1–{total} 章内",
                anchor=f"{kind}:{ch}"))
    return out


def _rule_function_repeat(outline: Any) -> list[dict]:
    """章功能重复：连续 ≥3 章承担同一功能，说明结构原地踏步。"""
    chapters = sorted((c for c in (getattr(outline, "chapters", None) or [])),
                      key=lambda c: int(getattr(c, "no", 0) or 0))
    if len(chapters) < 3:
        return []
    enum = outline_genre.function_enum()
    total = len(chapters)
    functions = [
        outline_genre.infer_function(c, total, [], enum) for c in chapters
    ]
    out: list[dict] = []
    run_start = 0
    for i in range(1, len(chapters) + 1):
        same = i < len(chapters) and functions[i] == functions[run_start]
        if same:
            continue
        run_len = i - run_start
        if run_len >= 3:
            start_ch = int(getattr(chapters[run_start], "no", 0) or 0)
            end_ch = int(getattr(chapters[i - 1], "no", 0) or 0)
            function = functions[run_start]
            out.append(_issue(
                "function_repeat", start_ch, "function",
                f"第 {start_ch}–{end_ch} 章连续 {run_len} 章都是「{function}」功能，节奏原地踏步",
                f"在区间中插入「冲突/升级/反转」章节，让功能有递进",
                level=LEVEL_WARN,
                anchor=f"{start_ch}-{end_ch}"))
        run_start = i
    return out


def _rule_foreshadow(outline: Any, world: Any) -> list[dict]:
    """伏笔只埋不收 / 回收章不可达 / 回收早于埋设。"""
    if world is None:
        return []
    total = len(list(getattr(outline, "chapters", None) or []))
    out: list[dict] = []
    for item in getattr(world, "foreshadowing", None) or []:
        name = str(getattr(item, "name", "") or "").strip()
        content = str(getattr(item, "content", "") or "").strip()
        buried = int(getattr(item, "buried_ch", 0) or 0)
        reveal = int(getattr(item, "reveal_ch", 0) or 0)
        if buried <= 0:
            continue
        label = name or content[:20] or "未命名伏笔"
        if reveal <= 0:
            out.append(_issue(
                "foreshadow_unresolved", buried, "foreshadowing",
                f"伏笔「{label}」只埋未收：没有安排回收章",
                "在 world.foreshadowing 的 reveal_ch 指定回收章，或在大纲后段安排回收",
                anchor=label))
        elif total and reveal > total:
            out.append(_issue(
                "foreshadow_unresolved", buried, "foreshadowing",
                f"伏笔「{label}」回收章 {reveal} 超出全书 {total} 章",
                f"把回收章调整到 1–{total}，确保正文能兑现",
                anchor=label))
        elif reveal < buried:
            out.append(_issue(
                "foreshadow_unresolved", buried, "foreshadowing",
                f"伏笔「{label}」回收章 {reveal} 早于埋设章 {buried}",
                "让回收发生在埋设之后",
                anchor=label))
    return out


def deterministic_issues(outline: Any, world: Any = None) -> list[dict]:
    """运行全部确定性规则（零 LLM、可复现）。"""
    issues: list[dict] = []
    issues.extend(_rule_volume_order(outline))
    issues.extend(_rule_key_nodes(outline))
    issues.extend(_rule_function_repeat(outline))
    issues.extend(_rule_foreshadow(outline, world))
    return issues


def _outline_text_for_semantic(outline: Any) -> str:
    """紧凑的大纲文本：字段截断 + 章节抽样，控制单次审读 token。"""
    chapters = sorted((c for c in (getattr(outline, "chapters", None) or [])),
                      key=lambda c: int(getattr(c, "no", 0) or 0))
    total = len(chapters)
    if total > _SEMANTIC_MAX_CHAPTERS:
        step = max(1, total // _SEMANTIC_MAX_CHAPTERS)
        sampled = chapters[::step][:_SEMANTIC_MAX_CHAPTERS]
        note = f"（全书 {total} 章，以下为等距抽样 {len(sampled)} 章）"
    else:
        sampled = chapters
        note = f"（全书 {total} 章）"
    lines = [note]
    for c in sampled:
        lines.append(
            f"第{c.no}章《{c.title}》"
            f"｜功能：{getattr(c, 'function', '') or '未标注'}"
            f"｜目标：{str(getattr(c, 'goal', '') or '')[:80]}"
            f"｜核心事件：{str(getattr(c, 'core_event', '') or '')[:80]}"
            f"｜人物动线：{str(getattr(c, 'character_moves', '') or '')[:60]}"
            f"｜伏笔：{str(getattr(c, 'foreshadowing', '') or '')[:40]}"
        )
    return "\n".join(lines)


def semantic_issues(outline: Any, world: Any, llm: Any) -> list[dict]:
    """一次模型语义审读：只找人物动机漏洞与世界观冲突，失败抛异常由调用方降级。"""
    world_text = ""
    if world is not None:
        chars = getattr(world, "characters", None) or []
        fores = getattr(world, "foreshadowing", None) or []
        world_text = (
            f"人物：{'、'.join(str(getattr(c, 'name', '')) for c in chars[:20])}\n"
            f"伏笔数：{len(fores)}"
        )
    system = (
        "你是资深网文结构编辑。只审大纲的结构与逻辑，不评价文笔。"
        "重点找：人物动机断裂、世界观/设定冲突。必须定位到具体章号与字段，"
        "不要输出「整体节奏偏慢」这类空话。输出严格 JSON。"
    )
    user = (
        f"【人物/世界观】\n{world_text or '（未生成世界观）'}\n\n"
        f"【大纲】\n{_outline_text_for_semantic(outline)}\n\n"
        "请输出 JSON：{\"issues\":[{\"ch\":8,\"field\":\"character_moves\","
        "\"message\":\"问题一句话\",\"suggestion\":\"修正方向\"}]}\n"
        "field 只能是 title/goal/core_event/conflict/character_moves/foreshadowing/function；"
        "ch 用大纲中的章号，全书级问题填 0；没有问题输出 {\"issues\":[]}。"
    )
    data = llm.chat_json(system, user, temperature=0.2, max_tokens=1800)
    items = data.get("issues") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    total = len(list(getattr(outline, "chapters", None) or []))
    out: list[dict] = []
    for item in items[:_SEMANTIC_MAX_ISSUES]:
        if not isinstance(item, dict):
            continue
        message = str(item.get("message") or "").strip()
        suggestion = str(item.get("suggestion") or "").strip()
        if not message:
            continue
        ch = int(item.get("ch") or 0)
        if total and (ch < 0 or ch > total):
            ch = 0
        field = str(item.get("field") or "chapter").strip()
        if field not in outline_genre.allowed_chapter_fields():
            field = "chapter"
        kind = str(item.get("kind") or "semantic").strip() or "semantic"
        # 语义问题按 REQ 一律标为「建议」，避免误报打击作者信任
        out.append(_issue(
            kind, ch, field, message[:500], suggestion[:500],
            level=LEVEL_SUGGEST,
            anchor=hashlib.sha1(message.encode("utf-8")).hexdigest()[:8]))
    return out


def collect_issues(outline: Any, world: Any = None, llm: Any = None,
                   allow_semantic: bool = True) -> dict:
    """规则 + 可选一次语义审读；返回结果与审读状态（供服务层落盘）。"""
    issues = deterministic_issues(outline, world)
    semantic_reviewed = False
    semantic_skipped = False
    semantic_error = ""
    if not allow_semantic or llm is None:
        semantic_skipped = True
        semantic_error = "" if allow_semantic else "已关闭语义审读"
    elif len(issues) >= _SEMANTIC_SKIP_THRESHOLD:
        # 规则已能定位足够问题，省掉一次模型调用（TECH-R38 §6 金额约束）
        semantic_skipped = True
    else:
        try:
            issues.extend(semantic_issues(outline, world, llm))
            semantic_reviewed = True
        except Exception as exc:  # noqa: BLE001 — 模型失败必须降级，不阻塞规则结果
            semantic_error = "语义审读失败，本次仅返回规则结果"
            logger.exception("大纲语义审读失败（降级为规则结果）: %s", exc)
    return {
        "issues": issues,
        "semantic_reviewed": semantic_reviewed,
        "semantic_skipped": semantic_skipped,
        "semantic_error": semantic_error,
    }
