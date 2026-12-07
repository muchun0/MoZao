# -*- coding: utf-8 -*-
"""R38 体裁模板：加载、schema 校验、提示词映射与章功能兜底（纯 Python、零 LLM）。

设计约束（REQ-R38 §6/§7）：
- 模板是配置不是代码：全部落 `genre_templates.json`，新增体裁只加 JSON；
- 模板只填充现有卷/章字段，本模块额外维护的只有统一的 `function`（章功能）字段；
- schema 不匹配的模板直接拒绝启用（加载时跳过，显式选用时抛 TemplateError）；
- 不重写节奏算法：节奏可视化复用 `agents/pacing.py`，本模块只做章功能归类。

章功能枚举的单一出处是 `genre_templates.json` 的 `_meta.function_enum`。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).with_name("genre_templates.json")

# 章功能兜底枚举：仅在配置文件缺失/损坏时使用，正常路径以 JSON 为准。
_FALLBACK_FUNCTION_ENUM = ("铺垫", "冲突", "升级", "反转", "收束", "过渡")

# 模板允许映射的章节字段（与 ChapterPlan 字段保持一致，禁止新增并行字段集）
_ALLOWED_CHAPTER_FIELDS = {
    "title", "goal", "timeline", "core_event", "conflict", "character_moves",
    "foreshadowing", "emotion", "transition", "tag", "volume_no", "cliffhanger",
    "function",
}
_ALLOWED_LEVELS = {"volume", "chapter"}
_TID_RE = re.compile(r"^[a-z0-9_]{2,64}$")

_cache_templates: dict[str, dict] | None = None
_cache_enum: tuple[str, ...] = _FALLBACK_FUNCTION_ENUM
_cache_errors: dict[str, str] = {}


class TemplateError(ValueError):
    """模板不存在、schema 不匹配或配置文件损坏。"""


def reset_cache() -> None:
    """清空进程内缓存（测试/热更新用）。"""
    global _cache_templates, _cache_enum, _cache_errors
    _cache_templates = None
    _cache_enum = _FALLBACK_FUNCTION_ENUM
    _cache_errors = {}


def _validate_template(tid: str, data: Any, enum: tuple[str, ...]) -> dict:
    """校验单个模板；不合法抛 TemplateError（调用方决定拒绝/跳过）。"""
    if not isinstance(tid, str) or not _TID_RE.match(tid):
        raise TemplateError(f"模板 id 非法：{tid!r}（只允许小写字母/数字/下划线）")
    if not isinstance(data, dict):
        raise TemplateError(f"模板 {tid} 必须是对象")
    label = str(data.get("label") or "").strip()
    if not label:
        raise TemplateError(f"模板 {tid} 缺少非空 label")

    applies_to = data.get("applies_to")
    if not isinstance(applies_to, list) or not applies_to or not all(
            isinstance(x, str) and x.strip() for x in applies_to):
        raise TemplateError(f"模板 {tid} 的 applies_to 必须是非空字符串数组")

    levels = data.get("levels")
    if not isinstance(levels, list) or "chapter" not in levels:
        raise TemplateError(f"模板 {tid} 的 levels 必须包含 chapter")
    if any(level not in _ALLOWED_LEVELS for level in levels):
        raise TemplateError(f"模板 {tid} 的 levels 含未知层级：{levels}")

    fields = data.get("chapter_fields")
    if not isinstance(fields, list) or "function" not in fields:
        raise TemplateError(f"模板 {tid} 的 chapter_fields 必须包含 function")
    unknown = set(fields) - _ALLOWED_CHAPTER_FIELDS
    if unknown:
        raise TemplateError(f"模板 {tid} 的 chapter_fields 含未知字段：{sorted(unknown)}")

    beats = data.get("beats")
    if not isinstance(beats, list) or not beats:
        raise TemplateError(f"模板 {tid} 的 beats 必须是非空数组")
    seen_vols: set[int] = set()
    total_ratio = 0.0
    for i, beat in enumerate(beats, start=1):
        if not isinstance(beat, dict):
            raise TemplateError(f"模板 {tid} 的 beat#{i} 必须是对象")
        vol = beat.get("vol")
        if not isinstance(vol, int) or vol < 1:
            raise TemplateError(f"模板 {tid} 的 beat#{i} vol 必须是正整数")
        if vol in seen_vols:
            raise TemplateError(f"模板 {tid} 的 beat vol 重复：{vol}")
        seen_vols.add(vol)
        ratio = beat.get("ratio")
        if not isinstance(ratio, (int, float)) or ratio <= 0:
            raise TemplateError(f"模板 {tid} 的 beat#{i} ratio 必须为正数")
        total_ratio += float(ratio)
        if not str(beat.get("name") or "").strip():
            raise TemplateError(f"模板 {tid} 的 beat#{i} 缺少 name")
        if beat.get("function") not in enum:
            raise TemplateError(
                f"模板 {tid} 的 beat#{i} function 不在枚举内：{beat.get('function')!r}")
    if abs(total_ratio - 1.0) > 0.05:
        raise TemplateError(f"模板 {tid} 的 beat 比例之和应约等于 1，当前 {total_ratio:.3f}")

    return {
        "id": tid,
        "label": label,
        "applies_to": [str(x).strip() for x in applies_to],
        "levels": list(levels),
        "chapter_fields": list(fields),
        "beats": [
            {
                "vol": int(b["vol"]),
                "ratio": float(b["ratio"]),
                "name": str(b["name"]).strip(),
                "function": b["function"],
                "desc": str(b.get("desc") or "").strip(),
            }
            for b in beats
        ],
        "guidance": str(data.get("guidance") or "").strip(),
    }


def _load(force: bool = False) -> tuple[dict[str, dict], tuple[str, ...]]:
    """读取并校验配置文件（进程内缓存一次；force=True 强制重读）。"""
    global _cache_templates, _cache_enum, _cache_errors
    if _cache_templates is not None and not force:
        return _cache_templates, _cache_enum

    templates: dict[str, dict] = {}
    errors: dict[str, str] = {}
    enum = _FALLBACK_FUNCTION_ENUM
    try:
        raw = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
        meta = raw.get("_meta") or {}
        meta_enum = meta.get("function_enum")
        if isinstance(meta_enum, list) and meta_enum and all(isinstance(x, str) for x in meta_enum):
            enum = tuple(meta_enum)
        else:
            logger.warning("体裁模板缺少 function_enum，使用内置兜底枚举")
        raw_templates = raw.get("templates")
        if not isinstance(raw_templates, dict):
            raise TemplateError("genre_templates.json 缺少 templates 对象")
        for tid, item in raw_templates.items():
            try:
                templates[tid] = _validate_template(tid, item, enum)
            except TemplateError as exc:
                errors[tid] = str(exc)
                logger.warning("体裁模板 %s 被拒绝：%s", tid, exc)
    except (OSError, json.JSONDecodeError, TemplateError) as exc:
        logger.exception("体裁模板加载失败，模板功能降级为空：%s", exc)
        templates = {}

    _cache_templates, _cache_enum, _cache_errors = templates, enum, errors
    return templates, enum


def function_enum() -> tuple[str, ...]:
    """章功能枚举（单一出处：genre_templates.json）。"""
    return _load()[1]


def allowed_chapter_fields() -> frozenset[str]:
    """模板允许映射的章节字段集合（只读，供校验器共用）。"""
    return frozenset(_ALLOWED_CHAPTER_FIELDS)


def load_templates(force: bool = False) -> dict[str, dict]:
    """返回所有通过 schema 校验的模板（id → 模板）。"""
    return _load(force=force)[0]


def template_error(tid: str) -> str:
    """返回某模板被拒绝的原因（未拒绝返回空串）。"""
    _load()
    return _cache_errors.get(tid, "")


def get_template(template_id: str | None) -> dict | None:
    """按 id 取模板；空 id 返回 None，未知/非法模板抛 TemplateError。"""
    tid = (template_id or "").strip()
    if not tid:
        return None
    templates = load_templates()
    if tid in templates:
        return templates[tid]
    reason = template_error(tid)
    raise TemplateError(reason or f"未知体裁模板：{tid}")


def list_templates(genre: str = "") -> list[dict]:
    """可用模板列表（含推荐标记），供前端选择器。"""
    templates = load_templates()
    recommended = recommend_template(genre)
    out = []
    for tid, tpl in templates.items():
        out.append({
            "id": tid,
            "label": tpl["label"],
            "applies_to": tpl["applies_to"],
            "levels": tpl["levels"],
            "chapter_fields": tpl["chapter_fields"],
            "beats": [dict(b) for b in tpl["beats"]],
            "guidance": tpl["guidance"],
            "recommended": tid == recommended,
        })
    return out


def recommend_template(genre: str) -> str:
    """按题材推荐模板：优先命中体裁关键词，兜底通用四步法。"""
    templates = load_templates()
    g = str(genre or "").lower()
    rules = (
        ("novel_three_act", ("小说", "网文", "玄幻", "都市", "言情", "科幻", "悬疑", "仙侠", "历史")),
        ("nonfiction_pyramid", ("干货", "非虚构", "知识", "教程", "课程", "方法论", "科普")),
        ("copy_aida", ("带货", "文案", "营销", "广告", "电商", "种草")),
    )
    for tid, keywords in rules:
        if tid in templates and any(k in g for k in keywords):
            return tid
    return "general_four_step" if "general_four_step" in templates else next(iter(templates), "")


def template_prompt_block(tpl: dict | None) -> str:
    """把模板转成大纲生成提示词块（空模板返回空串，保持关闭态提示词不变）。"""
    if not tpl:
        return ""
    enum = function_enum()
    lines = [f"【结构模板】{tpl['label']}（请严格按此结构组织全书）"]
    if "novel" not in tpl.get("applies_to", []):
        genres = "、".join(tpl.get("applies_to") or [])
        lines.append(
            f"本文不是传统叙事小说，适用体裁：{genres}；请按该体裁惯例组织内容，"
            "不要把小说套路（人物弧光/爽点/升级等）强行套用，但卷—章两级结构与字段名保持不变。"
        )
    levels = "、".join("分卷" if x == "volume" else "章节" for x in tpl["levels"])
    lines.append(f"层级：{levels}")
    lines.append("节拍与篇幅比例：")
    for i, beat in enumerate(tpl["beats"], start=1):
        desc = f"：{beat['desc']}" if beat.get("desc") else ""
        lines.append(
            f"{i}. 第{beat['vol']}卷 {beat['name']}（约 {round(beat['ratio'] * 100)}% 篇幅）"
            f"{desc}；主功能：{beat['function']}"
        )
    lines.append("每章必须填写 function 字段，取值只能是：" + "/".join(enum))
    if tpl.get("guidance"):
        lines.append("模板要求：" + tpl["guidance"])
    return "\n".join(lines)


def _function_from_tag(chapter: Any) -> str:
    """从章节标签/情绪里识别章功能（只做归类，不重写节奏算法）。"""
    text = " ".join(str(getattr(chapter, key, "") or "") for key in ("tag", "emotion", "title"))
    rules = (
        ("反转", ("反转", "揭秘", "真相", "翻盘")),
        ("收束", ("收束", "结局", "终章", "高潮", "卷末", "落幕")),
        ("升级", ("升级", "突破", "进阶", "成长", "爽点", "打脸", "逆袭")),
        ("冲突", ("冲突", "对抗", "矛盾", "危机", "虐点")),
        ("过渡", ("过渡", "日常", "缓冲", "铺垫")),
        ("铺垫", ("开局", "引子", "开篇")),
    )
    for function, keywords in rules:
        if any(k in text for k in keywords):
            return function
    return ""


def function_for_position(no: int, total: int, beats: list[dict], enum: tuple[str, ...]) -> str:
    """按章节在全书中的位置与模板节拍比例推导章功能（确定性兜底）。"""
    total = max(1, int(total or 0))
    pos = (max(1, int(no or 0)) - 0.5) / total
    cumulative = 0.0
    for beat in beats or []:
        cumulative += float(beat.get("ratio") or 0)
        if pos <= cumulative:
            function = beat.get("function")
            if function in enum:
                return function
            break
    if pos <= 0.1:
        return "铺垫"
    if pos >= 0.9:
        return "收束"
    return "冲突"


def infer_function(chapter: Any, total: int, beats: list[dict],
                   enum: tuple[str, ...] | None = None) -> str:
    """为单章推导章功能：标签优先，位置节拍兜底，结果必在枚举内。"""
    enum = enum or function_enum()
    current = str(getattr(chapter, "function", "") or "").strip()
    if current in enum:
        return current
    by_tag = _function_from_tag(chapter)
    if by_tag in enum:
        return by_tag
    return function_for_position(int(getattr(chapter, "no", 0) or 0), total, beats, enum)


def apply_template(outline: Any, tpl: dict | None) -> int:
    """把模板施加到大纲：只补/纠正每章 function，不覆盖其它字段。

    返回实际写入 function 的章节数。模板为空或大纲为空时原样返回 0。
    """
    if not tpl or outline is None:
        return 0
    chapters = list(getattr(outline, "chapters", None) or [])
    if not chapters:
        return 0
    enum = function_enum()
    beats = tpl.get("beats") or []
    total = len(chapters)
    filled = 0
    for chapter in chapters:
        current = str(getattr(chapter, "function", "") or "").strip()
        if current in enum:
            continue
        chapter.function = infer_function(chapter, total, beats, enum)
        filled += 1
    return filled
