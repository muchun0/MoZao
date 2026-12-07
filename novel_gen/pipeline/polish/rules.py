# -*- coding: utf-8 -*-
"""R36 确定性规则层与只读报告（零 LLM）。

- `scan_rules`：错别字、全半角标点、连续重复词、个人口癖，全部带字符区间。
- `build_report`：段落级 AI 痕迹清单 + 章内重复片段，供 FR-5 报告使用。
复用语quality.text_tools 的句子切分/归一化与 ai_taste 的唯一词表事实来源，
不另起第二套规则（AGENTS.md「业务数据单一事实来源」）。
"""
from __future__ import annotations

import re

from ..ai_taste import (
    CONNECTIVE_WORDS,
    EMOTION_WORDS,
    _FILLER_WORDS as FILLER_WORDS,  # noqa: PLC2701  ai_taste 是这些词表的唯一事实来源
    style_drift_metrics,
)
from ..quality.text_tools import iter_sentences, norm_sentence
from .constants import CORRECTION_PAIRS, PUNCT_TO_FULLWIDTH, TIC_MIN_COUNT, TIC_WORDS

_CJK_OR_NUM = r"[\u4e00-\u9fff0-9]"
_RUN_PUNCT = re.compile(r"([，。！？；：、])\1+")
_ASCII_PUNCT = re.compile(rf"(?<={_CJK_OR_NUM})([,;:!?()])(?={_CJK_OR_NUM})")
_DUP_CHAR = re.compile(r"([的了是在和与就都也又很更最不])\1")


def _item(subtype: str, span: tuple[int, int], original: str, suggested: str,
          reason: str, *, actionable: bool = True) -> dict:
    """构造统一规则条目（iid/status 由会话层补）。"""
    return {
        "kind": "rule",
        "subtype": subtype,
        "span": [int(span[0]), int(span[1])],
        "original": original,
        "suggested": suggested,
        "reason": reason,
        "actionable": actionable,
        "out_of_tier": False,
    }


def _scan_punctuation(seg: str, base: int) -> list[dict]:
    items: list[dict] = []
    for m in _RUN_PUNCT.finditer(seg):
        run = m.group(0)
        items.append(_item("punctuation", (base + m.start(), base + m.end()), run, run[0],
                           f"连续标点「{run}」应合并为一个"))
    for m in _ASCII_PUNCT.finditer(seg):
        ch = m.group(1)
        items.append(_item("punctuation", (base + m.start(), base + m.end()), ch,
                           PUNCT_TO_FULLWIDTH[ch], f"中文语境应使用全角标点「{PUNCT_TO_FULLWIDTH[ch]}」"))
    return items


def _scan_duplicate(seg: str, base: int) -> list[dict]:
    return [
        _item("duplicate", (base + m.start(), base + m.end()), m.group(0), m.group(1),
              f"相邻重复字「{m.group(0)}」应删除一个")
        for m in _DUP_CHAR.finditer(seg)
    ]


def _scan_typos(seg: str, base: int) -> list[dict]:
    items: list[dict] = []
    for wrong, right in CORRECTION_PAIRS.items():
        for m in re.finditer(re.escape(wrong), seg):
            items.append(_item("typo", (base + m.start(), base + m.end()), wrong, right,
                               f"疑似错别字：{wrong} → {right}"))
    return items


def _scan_tics(seg: str, base: int) -> list[dict]:
    """个人口癖：章内高频词提示（只建议人工改写，不自动替换）。"""
    items: list[dict] = []
    for word in TIC_WORDS:
        count = seg.count(word)
        if count < TIC_MIN_COUNT:
            continue
        pos = seg.find(word)
        items.append(_item("tic", (base + pos, base + pos + len(word)), word, word,
                           f"「{word}」全章出现 {count} 次，属高频口癖；建议保留必要处，其余改写",
                           actionable=False))
    return items


def _dedupe_overlaps(items: list[dict]) -> list[dict]:
    """按区间起点排序，后出现且与已保留区间重叠的条目丢弃（避免应用时错位）。"""
    items.sort(key=lambda it: (it["span"][0], it["span"][1]))
    kept: list[dict] = []
    last_end = -1
    for it in items:
        start, end = it["span"]
        if start < last_end:
            continue
        kept.append(it)
        last_end = max(last_end, end)
    return kept


def scan_rules(text: str, start: int = 0, end: int | None = None) -> list[dict]:
    """扫描指定区间（默认全章）的确定性规则问题，返回带区间的建议列表。"""
    text = text or ""
    start = max(0, int(start or 0))
    end = len(text) if end is None else min(len(text), int(end))
    if end <= start:
        return []
    seg = text[start:end]
    items = (_scan_punctuation(seg, start) + _scan_duplicate(seg, start)
             + _scan_typos(seg, start) + _scan_tics(seg, start))
    return _dedupe_overlaps(items)


def _paragraph_spans(text: str):
    """按换行切段并返回 (段落文本, 起始偏移)。"""
    offset = 0
    for para in (text or "").split("\n"):
        yield para, offset
        offset += len(para) + 1


def detect_ai_traces(text: str) -> list[dict]:
    """段落级 AI 痕迹清单（连接词/情绪词/填充词/明喻），每条带区间。"""
    hits: list[dict] = []
    for idx, (para, offset) in enumerate(_paragraph_spans(text), start=1):
        if len(para) < 40:
            continue
        found_conn = [w for w in CONNECTIVE_WORDS if w in para]
        found_emo = [w for w in EMOTION_WORDS if w in para]
        found_fill = [w for w in FILLER_WORDS if w in para]
        simile = para.count("像")
        kinds: list[str] = []
        if len(found_conn) >= 2:
            kinds.append("连接词堆砌")
        if len(found_emo) >= 3:
            kinds.append("情绪词直白宣告")
        if len(found_fill) >= 3:
            kinds.append("填充词口头禅")
        if simile >= 3:
            kinds.append("明喻过密")
        if not kinds:
            continue
        hits.append({
            "paragraph": idx,
            "span": [offset, offset + len(para)],
            "type": "、".join(kinds),
            "words": sorted(set(found_conn + found_emo + found_fill + (["像"] * simile))),
            "detail": f"第{idx}段命中：{'；'.join(kinds)}",
        })
    return hits


def _sentences_with_span(text: str):
    """带偏移的句子切分（复用 iter_sentences 的切句口径）。"""
    pos = 0
    for sentence, in_quote in iter_sentences(text or ""):
        idx = text.find(sentence, pos)
        if idx < 0:
            idx = pos
        yield sentence, idx, idx + len(sentence), in_quote
        pos = idx + len(sentence)


def detect_repetitions(text: str) -> list[dict]:
    """章内重复片段检测：归一化后同一句出现 ≥2 次即命中。"""
    groups: dict[str, list[dict]] = {}
    for sentence, start, end, _ in _sentences_with_span(text):
        norm = norm_sentence(sentence)
        if len(norm) < 8:
            continue
        groups.setdefault(norm, []).append(
            {"sentence": sentence.strip(), "span": [start, end]})
    hits: list[dict] = []
    for norm, rows in groups.items():
        if len(rows) < 2:
            continue
        hits.append({
            "type": "同句复读",
            "count": len(rows),
            "sentence": rows[0]["sentence"],
            "spans": [r["span"] for r in rows],
            "detail": f"同一句在章内出现 {len(rows)} 次：「{rows[0]['sentence'][:40]}」",
        })
    hits.sort(key=lambda h: -h["count"])
    return hits


def count_info_points(text: str) -> int:
    """信息点数量代理：有效分句数 + 数字个数（用于定向压缩的信息点不减提示）。"""
    clauses = [s for s in re.split(r"[，。；！？\n]+", text or "") if len(s.strip()) >= 3]
    numbers = re.findall(r"\d+", text or "")
    return len(clauses) + len(numbers)


def build_report(text: str) -> dict:
    """FR-5 只读报告：AI 痕迹分 + 段落级命中 + 重复片段 + 文风量化指标。"""
    text = text or ""
    try:
        from ..ai_taste import score_ai_taste
        score = int(score_ai_taste(text, use_llm=False))
    except Exception:  # 报告是只读增强，失败不得阻塞
        score = 100
    return {
        "ai_taste": {
            "score": score,
            "threshold": 60,
            "items": detect_ai_traces(text),
        },
        "repetition": {
            "items": detect_repetitions(text),
        },
        "metrics": style_drift_metrics(text),
        "info_points": count_info_points(text),
    }


__all__ = [
    "scan_rules",
    "detect_ai_traces",
    "detect_repetitions",
    "count_info_points",
    "build_report",
]
