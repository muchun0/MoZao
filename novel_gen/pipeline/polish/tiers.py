# -*- coding: utf-8 -*-
"""R36 三档润色契约与差异分类器（纯函数，可离线单测）。

档位不是提示词前缀，而是「允许改动类型」的白名单：
- L1 只允许标点/错别字/去重等纠错类改动；
- L2 在 L1 基础上允许表达优化，但改动比例受限且不得丢失数字信息；
- L3 允许更大比例的风格强化，但仍不得丢失数字信息。
越界改动返回 `out_of_tier=True`，由前端标红并要求作者显式确认（TECH §4）。
"""
from __future__ import annotations

import difflib
import logging
import re
from pathlib import Path

from .constants import (
    CORRECTION_PAIRS,
    TIER_CHANGE_LIMIT,
    TIER_LABELS,
)

logger = logging.getLogger("novel_gen.pipeline.polish")

_PROMPT_DIR = Path(__file__).resolve().parent.parent / "agents" / "prompts" / "polish"
_PROMPT_CACHE: dict[str, str] = {}

_CN_OR_NUM = r"[\u4e00-\u9fff0-9]"


def _all_punct_or_space(text: str) -> bool:
    """片段是否只由标点/空白组成（用于判定标点类改动）。"""
    return bool(text) and all((not ch.isalnum()) for ch in text)


def _is_duplicate_removal(original: str, start: int, end: int) -> bool:
    """删除的片段是否为相邻重复字符（如「他他」→「他」）。"""
    frag = original[start:end]
    if not frag or len(set(frag)) != 1:
        return False
    prev = original[start - 1] if start > 0 else ""
    nxt = original[end] if end < len(original) else ""
    return frag[0] == prev or frag[0] == nxt


def _punct_pair(a: str, b: str) -> bool:
    """半角标点 → 全角标点（或反过来）的一对一替换。"""
    return (a in ",;:!?()" and b in "，；：！？（）") or (b in ",;:!?()" and a in "，；：！？（）")


def _typo_pair(a: str, b: str) -> bool:
    """两字错别字词对是否命中保守错别字表。"""
    return CORRECTION_PAIRS.get(a) == b


def _drift_ratio(original: str, suggested: str) -> float:
    """字符级改动比例：改动字符数 / 原文长度。"""
    if not original:
        return 1.0 if suggested else 0.0
    sm = difflib.SequenceMatcher(None, original, suggested, autojunk=False)
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes()
                  if tag != "equal")
    return changed / max(1, len(original))


def _digits_preserved(original: str, suggested: str) -> bool:
    """数字信息不得丢失（L2/L3 信息点保护的最低成本代理）。"""
    for num in re.findall(r"\d+", original or ""):
        if num not in (suggested or ""):
            return False
    return True


def _apply_corrections(text: str) -> str:
    """把保守错别字表与半角标点一次性修正，用于 L1 快速判定。"""
    fixed = text or ""
    for wrong, right in CORRECTION_PAIRS.items():
        fixed = fixed.replace(wrong, right)
    for half, full in ((",", "，"), (";", "；"), (":", "："),
                       ("!", "！"), ("?", "？"), ("(", "（"), (")", "）")):
        fixed = fixed.replace(half, full)
    return fixed


def classify_change(original: str, suggested: str, tier: str) -> dict:
    """判定一条改动是否落在档位白名单内。

    Returns:
        {"allowed": bool, "out_of_tier": bool, "ratio": float,
         "categories": [...], "reason": str}
    """
    original = original or ""
    suggested = suggested or ""
    if tier not in TIER_LABELS:
        raise ValueError(f"未知润色档位: {tier}")
    if original == suggested:
        return {"allowed": True, "out_of_tier": False, "ratio": 0.0,
                "categories": [], "reason": "无改动"}

    ratio = round(_drift_ratio(original, suggested), 4)
    categories: list[str] = []

    if tier == "L1":
        # 快速路径：整段恰好等于「错别字表/半角标点」修正结果，直接判为纠错类
        if _apply_corrections(original) == suggested:
            return {"allowed": True, "out_of_tier": False, "ratio": ratio,
                    "categories": ["typo", "punct"], "reason": "纠错类改动"}
        sm = difflib.SequenceMatcher(None, original, suggested, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            a, b = original[i1:i2], suggested[j1:j2]
            if tag in ("delete", "insert"):
                if _all_punct_or_space(a) or _all_punct_or_space(b):
                    categories.append("punct")
                    continue
                if tag == "delete" and _is_duplicate_removal(original, i1, i2):
                    categories.append("duplicate")
                    continue
                return {"allowed": False, "out_of_tier": True, "ratio": ratio,
                        "categories": categories, "reason": "L1 不允许增删正文内容"}
            # replace：只允许标点归一/错别字/同字符
            if _all_punct_or_space(a) or _all_punct_or_space(b):
                categories.append("punct")
                continue
            if _typo_pair(a, b):
                categories.append("typo")
                continue
            if len(a) == len(b) and all(
                    x == y or _punct_pair(x, y) or CORRECTION_PAIRS.get(x) == y
                    for x, y in zip(a, b)):
                categories.append("typo")
                continue
            return {"allowed": False, "out_of_tier": True, "ratio": ratio,
                    "categories": categories,
                    "reason": "L1 检测到同义改写/句式重写（越界）"}
        return {"allowed": True, "out_of_tier": False, "ratio": ratio,
                "categories": sorted(set(categories)), "reason": "纠错类改动"}

    # L2 / L3：按改动比例 + 数字信息保护判定
    if not _digits_preserved(original, suggested):
        return {"allowed": False, "out_of_tier": True, "ratio": ratio,
                "categories": ["info-loss"], "reason": "改动丢失数字信息（越界）"}
    limit = TIER_CHANGE_LIMIT[tier]
    allowed = ratio <= limit
    category = "expression" if tier == "L2" else "style"
    return {"allowed": allowed, "out_of_tier": not allowed, "ratio": ratio,
            "categories": [category],
            "reason": "" if allowed else f"{tier} 改动比例 {ratio:.0%} 超限 {limit:.0%}（越界）"}


def load_polish_prompt(name: str) -> str:
    """加载润色提示词 `agents/prompts/polish/{name}.md`（带缓存，缺失返回空串）。

    `name` 只允许安全文件名，禁止路径穿越。
    """
    if "/" in name or "\\" in name or ".." in name:
        logger.warning("polish prompt 名称非法（拒绝路径穿越）: %s", name)
        return ""
    if name not in _PROMPT_CACHE:
        try:
            path = _PROMPT_DIR / f"{name}.md"
            _PROMPT_CACHE[name] = path.read_text(encoding="utf-8")
        except OSError:
            logger.warning("polish prompt 加载失败（回退内置兜底）: %s", name, exc_info=True)
            _PROMPT_CACHE[name] = ""
    return _PROMPT_CACHE[name]


__all__ = ["TIER_LABELS", "classify_change", "load_polish_prompt"]
